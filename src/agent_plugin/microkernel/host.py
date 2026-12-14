"""Trusted plugins on one asyncio event loop. Stage, publish, then drain."""

from __future__ import annotations

import asyncio
import inspect
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from agentscope.agent import Agent, ContextConfig, InjectionConfig, ReActConfig
from agentscope.model import ChatModelBase
from agentscope.pipeline import TeamMember, TeamPipeline
from agentscope.sop import SOP, SOPEngine, SOPStepBase
from agentscope.tool import ToolGroup, Toolkit
from fastapi import FastAPI, HTTPException
from packaging.specifiers import SpecifierSet
from packaging.version import Version
from starlette.responses import JSONResponse
from starlette.routing import Match, Mount

from .context import (
    Contributions,
    PluginContext,
)
from .errors import (
    CapabilityDeniedError,
    DependencyResolutionError,
    PluginConflictError,
    PluginError,
)
from .ledger import TeardownLedger
from .lifetime import (
    Generation,
    ManagedAgent,
    ManagedSOP,
    ManagedTeam,
    ManagedTool,
    ReplyGuard,
    Snapshot,
)
from .manifest import CapabilitySpec, PluginManifest
from .providers import (
    Authorize,
    Binding,
    Principal,
    Provider,
    RemoteEndpoint,
    prepare_entry,
)

ConflictPolicy = Literal["error", "namespace"]
RegisterCallable = Callable[[PluginContext], Any]


@dataclass
class LoadedPluginRecord:
    """已激活插件运行时状态记录."""

    manifest: PluginManifest
    generation: int
    plugin_dir: Path | None
    context: PluginContext
    ledger: TeardownLedger
    lifetime: Generation
    providers: dict[str, Provider]

    @property
    def active(self):
        return self.lifetime.active


class AgentPluginHost:
    """AgentScope 2.0 多层次插件化微内核宿主."""

    @staticmethod
    def topological_sort_manifests(manifests: list[PluginManifest]) -> list[PluginManifest]:
        """对一批插件清单按 `requires` 执行 Kahn 拓扑排序，自动检出缺失依赖与循环依赖."""
        by_id = {m.id: m for m in manifests}
        if len(by_id) != len(manifests):
            raise PluginError("发现重复的插件 manifest.id")

        in_degree: dict[str, int] = {m.id: 0 for m in manifests}
        dependents: dict[str, list[str]] = {m.id: [] for m in manifests}

        for m in manifests:
            for req in m.requires:
                if req not in by_id:
                    raise DependencyResolutionError(f"插件 '{m.id}' 依赖未找到的前置插件 '{req}'")
                in_degree[m.id] += 1
                dependents[req].append(m.id)

        queue = deque(sorted(pid for pid, deg in in_degree.items() if deg == 0))
        ordered: list[PluginManifest] = []

        while queue:
            cur = queue.popleft()
            ordered.append(by_id[cur])
            for nxt in sorted(dependents[cur]):
                in_degree[nxt] -= 1
                if in_degree[nxt] == 0:
                    queue.append(nxt)

        if len(ordered) != len(manifests):
            stuck = sorted(pid for pid, deg in in_degree.items() if deg > 0)
            raise DependencyResolutionError(f"检测到插件循环依赖环路: {stuck}")

        return ordered

    def __init__(
        self,
        *,
        conflict_policy: ConflictPolicy = "namespace",
        authorize: Authorize | None = None,
        allowed_plugins: frozenset[str] | None = None,
        allow_local_code: bool = True,
        remote_endpoints: dict[tuple[str, str], RemoteEndpoint] | None = None,
    ) -> None:
        if conflict_policy not in ("namespace", "error"):
            raise ValueError("不支持静默覆盖，请使用 namespace 或 error")
        self.conflict_policy = conflict_policy
        self._generation_seq = 0
        self._plugins: dict[str, LoadedPluginRecord] = {}
        self._writer = asyncio.Lock()
        self._authorize = authorize
        self._allowed = allowed_plugins
        self._allow_local_code = allow_local_code
        self._remote = dict(remote_endpoints or {})
        self._retiring: dict[asyncio.Task, LoadedPluginRecord] = {}
        self.cleanup_errors: list[Exception] = []

    def is_context_active(self, plugin_id: str, generation: int) -> bool:
        rec = self._plugins.get(plugin_id)
        return bool(rec and rec.active and rec.generation == generation)

    def _resources(self, exclude: str | None = None) -> Contributions:
        result = Contributions()
        for pid, record in self._plugins.items():
            if pid != exclude:
                result.merge(record.context.resources)
        return result

    def _snapshot(self):
        return Snapshot(*(r.lifetime for r in self._plugins.values()))

    def find_tool_owner(self, tool_name: str, *, exclude: str | None = None) -> str | None:
        for pid, record in self._plugins.items():
            if pid != exclude and tool_name in record.context.resources.tool_names():
                return pid
        return None

    def _check_dependents(self, plugin_id: str) -> None:
        users = [
            r.manifest.id
            for r in (*self._plugins.values(), *self._retiring.values())
            if plugin_id in r.manifest.requires
        ]
        if users:
            raise DependencyResolutionError(f"禁止卸载或替换 '{plugin_id}'：仍被 {users} 依赖")

    def _retire(self, record: LoadedPluginRecord) -> asyncio.Task:
        record.lifetime.active = False

        async def drain():
            try:
                await record.lifetime.idle.wait()
                return await record.ledger.teardown_all()
            finally:
                self._retiring.pop(asyncio.current_task(), None)

        def finished(task):
            self._retiring.pop(task, None)
            if not task.cancelled() and task.exception() is not None:
                self.cleanup_errors.append(task.exception())

        task = asyncio.create_task(drain())
        self._retiring[task] = record
        task.add_done_callback(finished)
        return task

    async def load_plugin(
        self,
        manifest: PluginManifest,
        register_fn: RegisterCallable | None = None,
        *,
        plugin_dir: Path | None = None,
        reuse: bool = False,
    ) -> LoadedPluginRecord:
        """Publish one validated generation. A replacement prewarms every declared provider."""
        async with self._writer:
            pid = manifest.id
            if self._allowed is not None and pid not in self._allowed:
                raise CapabilityDeniedError(f"未授权加载插件 {pid}")
            if not self._allow_local_code and (
                register_fn is not None or manifest.entry or any(spec.factory for spec in manifest.provides)
            ):
                raise CapabilityDeniedError(f"禁用本地插件入口: {pid}")
            old = self._plugins.get(pid)
            if old and reuse:
                if old.manifest != manifest or old.plugin_dir != plugin_dir:
                    raise PluginConflictError(f"{pid} 已激活，请显式升级")
                return old
            if old:
                self._check_dependents(pid)
            for new in manifest.provides:
                for active in self._plugins.values():
                    prior = active.providers.get(new.id)
                    if prior and Version(prior.spec.version) == Version(new.version):
                        self._check_contract(prior.spec, new)
            for req in manifest.requires:
                if req == pid or req not in self._plugins:
                    raise DependencyResolutionError(f"插件 '{pid}' 依赖未激活: {req}")
            self._generation_seq += 1
            gen = self._generation_seq
            ledger = TeardownLedger(pid, gen)
            ctx = PluginContext(
                host=self, manifest=manifest, plugin_dir=plugin_dir, generation=gen, ledger=ledger
            )
            record = LoadedPluginRecord(manifest, gen, plugin_dir, ctx, ledger, Generation(pid, gen), {})
            try:
                if register_fn is None and manifest.entry:
                    if not plugin_dir:
                        raise PluginError("缺少注册函数或插件目录")
                    register_fn = prepare_entry(plugin_dir, manifest.entry)()
                if register_fn:
                    result = register_fn(ctx)
                    if inspect.isawaitable(result):
                        await result
                ctx._registering = False
                self._resources(exclude=pid).merge(ctx.resources)
                for spec in manifest.provides:
                    if "providers" not in manifest.capabilities:
                        raise CapabilityDeniedError("声明 provides 需要 providers 权限")
                    if spec.id in record.providers:
                        raise PluginConflictError(f"重复能力: {spec.id}")
                    if spec.factory:
                        if not plugin_dir:
                            raise PluginError(f"缺少插件目录: {pid}")
                        loader = prepare_entry(plugin_dir, spec.factory)
                    else:
                        endpoint = self._remote.get((pid, spec.id))
                        if not endpoint or endpoint.contract != spec:
                            raise CapabilityDeniedError(f"远程能力未获批准或契约漂移: {pid}/{spec.id}")

                        def loader(target=endpoint):
                            return target.open

                    provider = Provider(spec, record.lifetime, loader)
                    record.providers[spec.id] = provider
                    ledger.record("provider", spec.id, provider.close)
                    if old:
                        async with asyncio.timeout(spec.timeout_seconds):
                            await provider.start()
            except BaseException:
                ctx._registering = False
                await asyncio.shield(self._retire(record))
                raise

            # No await between publishing and closing admission to the old version.
            self._plugins[pid] = record
            cleanup = self._retire(old) if old else None
        if cleanup:
            await asyncio.shield(cleanup)
        return record

    @staticmethod
    def _check_contract(previous: CapabilitySpec, candidate: CapabilitySpec) -> None:
        for key in ("input_schema", "output_schema", "permission", "effect"):
            if getattr(previous, key) != getattr(candidate, key):
                raise PluginConflictError(f"{candidate.id}@{candidate.version} 同版本契约不兼容: {key}")

    @staticmethod
    def _scan(plugins_root: str | Path) -> dict[str, tuple[PluginManifest, Path]]:
        root = Path(plugins_root).resolve()
        found = {}
        for path in sorted(root.glob("*/plugin.json")):
            manifest = PluginManifest.from_json_file(path)
            if manifest.id in found:
                raise PluginConflictError(f"重复插件 ID: {manifest.id}")
            found[manifest.id] = (manifest, path.parent)

        return found

    async def discover_and_load_directory(
        self, plugins_root: str | Path, *, only_ids: set[str] | None = None
    ) -> list[LoadedPluginRecord]:
        """Load selected plugins with prerequisites. Reuse active prerequisites."""
        return await self._activate(self._scan(plugins_root), only_ids, reuse=False)

    async def _activate(self, found, only_ids, *, reuse: bool):
        selected = set()
        pending = list(found if only_ids is None else only_ids)
        while pending:
            pid = pending.pop()
            if pid in selected:
                continue
            if pid not in found:
                raise DependencyResolutionError(f"找不到插件 {pid}")
            selected.add(pid)
            pending.extend(found[pid][0].requires)
        ordered = self.topological_sort_manifests([found[k][0] for k in selected])
        loaded = []
        for m in ordered:
            prerequisite = only_ids is not None and m.id not in only_ids
            loaded.append(await self.load_plugin(m, plugin_dir=found[m.id][1], reuse=reuse or prerequisite))
        return loaded

    async def unload_plugin(self, plugin_id: str, *, force: bool = False) -> list[str]:
        """Even legacy force=True may not detach an active dependency."""
        async with self._writer:
            if plugin_id not in self._plugins:
                return []
            self._check_dependents(plugin_id)
            task = self._retire(self._plugins.pop(plugin_id))
        return await asyncio.shield(task)

    def _visible(self, principal, manifests):
        for manifest in manifests:
            if self._allowed is not None and manifest.id not in self._allowed:
                continue
            for spec in manifest.provides:
                if spec.permission in principal.grants and (spec.effect == "read" or self._authorize):
                    yield manifest.id, spec

    def catalog(self, principal: Principal) -> list[dict]:
        items = self._visible(principal, (r.manifest for r in self._plugins.values()))
        return [
            {
                "plugin_id": pid,
                "id": spec.id,
                "version": spec.version,
                "effect": spec.effect,
                "description": spec.description,
            }
            for pid, spec in items
        ]

    def _choose(self, manifests, capability_id, principal, version, plugin_id):
        constraint = SpecifierSet(version)
        matches = [
            pid
            for pid, spec in self._visible(principal, manifests)
            if spec.id == capability_id
            and spec.version in constraint
            and (plugin_id is None or pid == plugin_id)
        ]
        if not matches:
            raise CapabilityDeniedError(f"无可用能力: {capability_id} {version}")
        if len(matches) > 1:
            raise PluginConflictError(f"多个实现匹配 {capability_id}，请指定 plugin_id")
        return matches[0]

    async def resolve(
        self,
        plugins_root: str | Path,
        capability_id: str,
        principal: Principal,
        *,
        version: str = "",
        plugin_id: str | None = None,
    ) -> Binding:
        """Choose by manifest only. Activate just this provider's dependency closure."""
        found = self._scan(plugins_root)
        pid = self._choose((m for m, _ in found.values()), capability_id, principal, version, plugin_id)
        await self._activate(found, {pid}, reuse=True)
        return self.bind(capability_id, principal, version=version, plugin_id=pid)

    def bind(
        self, capability_id: str, principal: Principal, *, version: str = "", plugin_id: str | None = None
    ) -> Binding:
        pid = self._choose(
            (r.manifest for r in self._plugins.values()), capability_id, principal, version, plugin_id
        )
        return Binding(self._plugins[pid].providers[capability_id], principal, self._authorize)

    def snapshot(self) -> dict[str, Any]:
        """导出当前微内核宿主各层资源全景快照（供实验举证与运行时监控使用）."""
        view = self._resources()
        sorted_mws = sorted(
            view.middlewares.values(), key=lambda x: (x.priority, x.plugin_id, x.middleware_id)
        )
        sorted_steps = sorted(view.sop_steps.values(), key=lambda x: (x.order, x.plugin_id, x.step_id))
        return {
            "active_plugins": [
                {
                    "id": r.manifest.id,
                    "version": r.manifest.version,
                    "layer": r.manifest.layer,
                    "source_repo": r.manifest.source_repo,
                    "generation": r.generation,
                    "provider_starts": {k: v.starts for k, v in r.providers.items()},
                    "contributions_count": len(r.ledger.entries),
                }
                for r in self._plugins.values()
                if r.active
            ],
            "draining": [f"{r.manifest.id}@{r.generation}" for r in self._retiring.values()],
            "cleanup_failures": len(self.cleanup_errors),
            "basic_tools": [t.name for t in view.basic_tools.values()],
            "tool_groups": list(view.tool_groups.keys()),
            "skill_loaders_count": len(view.skill_loaders),
            "mcp_clients": [c.name for c in view.mcp_clients.values()],
            "middlewares_ordered": [f"{m.priority}:{m.plugin_id}.{m.middleware_id}" for m in sorted_mws],
            "subagents": list(view.subagents.keys()),
            "sop_steps_ordered": [f"{s.order}:{getattr(s.step, 'subject', s.step_id)}" for s in sorted_steps],
            "http_prefixes": list(view.http_routers.keys()),
        }

    # ==========================================================================
    # 四种多层次合成器（将已注册插件一键编译为不同形态的 AgentScope 2.0 运行时）
    # ==========================================================================
    def build_toolkit(
        self, *, bindings: tuple[Binding, ...] = (), include_registered: bool = True
    ) -> Toolkit:
        view = self._resources() if include_registered else Contributions()
        snapshot = self._snapshot()
        tools = [ManagedTool(t, snapshot) for t in view.basic_tools.values()]
        names = view.tool_names() | {"Skill", "reset_tools", "TeamAssign"}
        for binding in bindings:
            tool = binding.as_tool()
            if tool.name in names:
                raise PluginConflictError(f"工具名冲突: {tool.name}")
            names.add(tool.name)
            tools.append(tool)
        groups = [
            ToolGroup(
                name=g.name,
                description=g.description,
                instructions=g.instructions,
                tools=[ManagedTool(t, snapshot) for t in g.tools],
            )
            for _, g in view.tool_groups.values()
        ]
        return Toolkit(
            tools=tools,
            skills_or_loaders=list(view.skill_loaders.values()),
            mcps=list(view.mcp_clients.values()),
            tool_groups=groups,
        )

    def get_ordered_middlewares(self, *, inherited: bool = False) -> list[Any]:
        return [
            item.middleware
            for item in sorted(
                self._resources().middlewares.values(),
                key=lambda x: (x.priority, x.plugin_id, x.middleware_id),
            )
            if not inherited or item.propagate
        ]

    def build_monolithic_agent(
        self,
        *,
        name: str,
        system_prompt: str,
        model: ChatModelBase,
        max_iters: int = 6,
        bindings: tuple[Binding, ...] = (),
        include_registered: bool = True,
    ) -> Agent:
        """合成形态 A：单智能体 + 渐进式 `ToolGroup`/`Skill` + 洋葱治理切面栈."""
        return ManagedAgent(
            snapshot=self._snapshot(),
            name=name,
            system_prompt=system_prompt,
            model=model,
            toolkit=self.build_toolkit(bindings=bindings, include_registered=include_registered),
            middlewares=self.get_ordered_middlewares(),
            context_config=ContextConfig(trigger_ratio=0.8, reserve_ratio=0.15, context_buffer_ratio=0.2),
            react_config=ReActConfig(max_iters=max_iters),
            injection_config=InjectionConfig(inject_runtime_state=False),
        )

    def build_team_pipeline(
        self,
        *,
        leader_name: str,
        leader_prompt: str,
        leader_model: ChatModelBase,
        reset_members: bool = True,
    ) -> TeamPipeline:
        """合成形态 B：Leader 挂接全局治理切面与技能包，动态调度各插件贡献的专职 `TeamMember`."""
        leader = Agent(
            name=leader_name,
            system_prompt=leader_prompt,
            model=leader_model,
            toolkit=Toolkit(skills_or_loaders=list(self._resources().skill_loaders.values())),
            middlewares=self.get_ordered_middlewares(),
            react_config=ReActConfig(max_iters=6),
            injection_config=InjectionConfig(inject_runtime_state=False),
        )
        members = []
        for name, (factory, description) in self._resources().subagents.items():
            policies = self.get_ordered_middlewares(inherited=True)
            if isinstance(factory, Agent):
                if policies:
                    raise PluginError(f"{name} 需要成员工厂以继承治理策略")
                member = factory
            else:
                member = factory([ReplyGuard(self._snapshot()), *policies])
            if member.name != name:
                raise PluginError(f"成员工厂名称不匹配: {name}")
            members.append(TeamMember(agent=member, description=description))
        return ManagedTeam(
            snapshot=self._snapshot(), leader=leader, members=members, reset_members=reset_members
        )

    def build_sop_engine(self) -> SOPEngine:
        steps = []
        for item in sorted(
            self._resources().sop_steps.values(), key=lambda x: (x.order, x.plugin_id, x.step_id)
        ):
            policies = self.get_ordered_middlewares(inherited=True)
            if isinstance(item.step, SOPStepBase):
                if policies:
                    raise PluginError(f"{item.step_id} 需要步骤工厂以继承治理策略")
                steps.append(item.step)
            else:
                steps.append(item.step([ReplyGuard(self._snapshot()), *policies]))
        return ManagedSOP(snapshot=self._snapshot(), sop=SOP(name="plugin_synthesized_sop", steps=steps))

    def build_fastapi_gateway(
        self, *, title: str = "AgentPlugin Unified Gateway", enable_admin: bool = False
    ) -> FastAPI:
        """Resolve routes per request, including mounts added or replaced after construction."""
        gateway = FastAPI(title=title, version="0.2.0")
        if enable_admin:

            @gateway.get("/plugins/status")
            async def plugins_status():
                return self.snapshot()

            @gateway.delete("/plugins/{plugin_id}")
            async def hot_unload_endpoint(plugin_id: str):
                if plugin_id not in self._plugins:
                    raise HTTPException(status_code=404, detail="Plugin not active")
                try:
                    revoked = await self.unload_plugin(plugin_id)
                except DependencyResolutionError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                return {"unloaded": plugin_id, "revoked_resources": revoked}

        async def dispatch(scope, receive, send):
            for item in self._resources().http_routers.values():
                mount = Mount(item.prefix, app=item.router)
                match, child = mount.matches(scope)
                if match == Match.FULL:
                    with self._plugins[item.plugin_id].lifetime.use():
                        await mount.handle({**scope, **child}, receive, send)
                    return
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1000})
            else:
                await JSONResponse({"detail": "Not Found"}, status_code=404)(scope, receive, send)

        gateway.mount("/", dispatch)
        return gateway
