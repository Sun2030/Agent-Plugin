"""声明式插件微内核宿主 (`AgentPluginHost`).

核心职责：
1. 扫描 `plugins/*/plugin.json`，执行 Kahn 依赖拓扑排序与环路检测；
2. 分配世代号（`generation`）与 `TeardownLedger`，调用插件入口完成各层次能力装载；
3. 支持将同一批已装载插件按需合成为四种不同运行形态：
   - 形态 A：单智能体渐进工具箱形态 (`build_monolithic_agent`)
   - 形态 B：主从多智能体协作团队形态 (`build_team_pipeline`)
   - 形态 C：里程碑标准作业状态机形态 (`build_sop_engine`)
   - 形态 D：统一 FastAPI 应用网关形态 (`build_fastapi_gateway`)
4. 支持运行时安全热卸载 (`unload_plugin`)：前置检查反向依赖、逆序执行 `TeardownLedger`、
   递增世代栅栏使残留引用立即失效（`StalePluginContextError`）。
"""

from __future__ import annotations

import importlib.util
import inspect
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from agentscope.agent import Agent, ContextConfig, InjectionConfig, ReActConfig
from agentscope.mcp import MCPClient
from agentscope.model import ChatModelBase
from agentscope.pipeline import TeamMember, TeamPipeline
from agentscope.skill import LocalSkillLoader
from agentscope.sop import SOP, SOPEngine
from agentscope.tool import ToolBase, ToolGroup, Toolkit
from fastapi import FastAPI, HTTPException

from .context import (
    PluginContext,
    RegisteredHTTPRouter,
    RegisteredMiddleware,
    RegisteredSOPStep,
)
from .errors import DependencyResolutionError, PluginError
from .ledger import TeardownLedger
from .manifest import PluginManifest

ConflictPolicy = Literal["error", "namespace", "override"]
RegisterCallable = Callable[[PluginContext], Any]


@dataclass
class LoadedPluginRecord:
    """已激活插件运行时状态记录."""

    manifest: PluginManifest
    generation: int
    plugin_dir: Path | None
    context: PluginContext
    ledger: TeardownLedger
    active: bool = True


class AgentPluginHost:
    """AgentScope 2.0 多层次插件化微内核宿主."""

    def __init__(self, *, conflict_policy: ConflictPolicy = "namespace") -> None:
        self.conflict_policy: ConflictPolicy = conflict_policy
        self._generation_seq: int = 0
        self._plugins: dict[str, LoadedPluginRecord] = {}

        # 各层次受控注册表
        self._basic_tools: dict[tuple[str, str], ToolBase] = {}
        self._tool_groups: dict[str, tuple[str, ToolGroup]] = {}
        self._skill_loaders: dict[str, LocalSkillLoader] = {}
        self._mcp_clients: dict[str, MCPClient] = {}
        self._middlewares: dict[str, RegisteredMiddleware] = {}
        self._subagents: dict[str, tuple[str, TeamMember]] = {}
        self._sop_steps: dict[str, RegisteredSOPStep] = {}
        self._http_routers: dict[str, RegisteredHTTPRouter] = {}

    def is_context_active(self, plugin_id: str, generation: int) -> bool:
        rec = self._plugins.get(plugin_id)
        return bool(rec and rec.active and rec.generation == generation)

    def find_tool_owner(self, tool_name: str) -> str | None:
        for pid, tname in self._basic_tools:
            if tname == tool_name:
                return pid
        for pid, grp in self._tool_groups.values():
            if any(t.name == tool_name for t in grp.tools):
                return pid
        return None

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
                    raise DependencyResolutionError(
                        f"插件 '{m.id}' 依赖未找到的前置插件 '{req}'"
                    )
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

    async def load_plugin(
        self,
        manifest: PluginManifest,
        register_fn: RegisterCallable,
        *,
        plugin_dir: Path | None = None,
    ) -> LoadedPluginRecord:
        """装载单个插件（若已存在旧世代实例则先原子卸载替换）."""
        for req in manifest.requires:
            if req not in self._plugins or not self._plugins[req].active:
                raise DependencyResolutionError(
                    f"无法装载插件 '{manifest.id}'：前置依赖插件 '{req}' 尚未激活"
                )

        if manifest.id in self._plugins:
            await self.unload_plugin(manifest.id, force=True)

        self._generation_seq += 1
        gen = self._generation_seq
        ledger = TeardownLedger(manifest.id, gen)
        ctx = PluginContext(
            host=self,
            manifest=manifest,
            plugin_dir=plugin_dir,
            generation=gen,
            ledger=ledger,
        )
        record = LoadedPluginRecord(
            manifest=manifest,
            generation=gen,
            plugin_dir=plugin_dir,
            context=ctx,
            ledger=ledger,
            active=True,
        )
        self._plugins[manifest.id] = record

        try:
            res = register_fn(ctx)
            if inspect.isawaitable(res):
                await res
        except Exception:
            record.active = False
            await ledger.teardown_all()
            self._plugins.pop(manifest.id, None)
            raise

        return record

    async def discover_and_load_directory(
        self,
        plugins_root: str | Path,
        *,
        only_ids: set[str] | None = None,
    ) -> list[LoadedPluginRecord]:
        """扫描目录内所有 `*/plugin.json`，按依赖拓扑顺序动态导入并注册."""
        root = Path(plugins_root).resolve()
        discovered: list[tuple[PluginManifest, Path]] = []
        for manifest_path in sorted(root.glob("*/plugin.json")):
            manifest = PluginManifest.from_json_file(manifest_path)
            if only_ids is not None and manifest.id not in only_ids:
                continue
            discovered.append((manifest, manifest_path.parent))

        dir_by_id = {m.id: d for m, d in discovered}
        ordered = self.topological_sort_manifests([m for m, _ in discovered])

        loaded: list[LoadedPluginRecord] = []
        for manifest in ordered:
            pdir = dir_by_id[manifest.id]
            mod_name, _, fn_name = manifest.entry.partition(":")
            fn_name = fn_name or "register"
            entry_file = pdir / f"{mod_name}.py"
            if not entry_file.is_file():
                raise PluginError(f"插件 '{manifest.id}' 缺少入口文件: {entry_file}")

            spec = importlib.util.spec_from_file_location(
                f"_dyn_plugin_{manifest.id}_{self._generation_seq + 1}",
                entry_file,
            )
            if spec is None or spec.loader is None:
                raise PluginError(f"无法构建插件模块加载器: {entry_file}")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            register_fn = getattr(module, fn_name, None)
            if not callable(register_fn):
                raise PluginError(f"插件入口 {entry_file}:{fn_name} 不可调用")

            rec = await self.load_plugin(manifest, register_fn, plugin_dir=pdir)
            loaded.append(rec)

        return loaded

    async def unload_plugin(self, plugin_id: str, *, force: bool = False) -> list[str]:
        """安全热卸载指定插件，逆序回收其注册的所有工具、切面、子智能体与路由."""
        rec = self._plugins.get(plugin_id)
        if rec is None:
            return []

        if not force:
            dependents = [
                pid
                for pid, other in self._plugins.items()
                if pid != plugin_id and other.active and plugin_id in other.manifest.requires
            ]
            if dependents:
                raise DependencyResolutionError(
                    f"禁止卸载插件 '{plugin_id}'：仍被活跃插件 {dependents} 依赖"
                )

        rec.active = False
        revoked = await rec.ledger.teardown_all()
        self._plugins.pop(plugin_id, None)
        return revoked

    def snapshot(self) -> dict[str, Any]:
        """导出当前微内核宿主各层资源全景快照（供实验举证与运行时监控使用）."""
        sorted_mws = sorted(self._middlewares.values(), key=lambda x: (x.priority, x.middleware_id))
        sorted_steps = sorted(self._sop_steps.values(), key=lambda x: (x.order, x.step_id))
        return {
            "active_plugins": [
                {
                    "id": r.manifest.id,
                    "version": r.manifest.version,
                    "layer": r.manifest.layer,
                    "source_repo": r.manifest.source_repo,
                    "generation": r.generation,
                    "contributions_count": len(r.ledger.entries),
                }
                for r in self._plugins.values()
                if r.active
            ],
            "basic_tools": [t.name for t in self._basic_tools.values()],
            "tool_groups": list(self._tool_groups.keys()),
            "skill_loaders_count": len(self._skill_loaders),
            "mcp_clients": [c.name for c in self._mcp_clients.values()],
            "middlewares_ordered": [
                f"{m.priority}:{m.plugin_id}.{m.middleware_id}" for m in sorted_mws
            ],
            "subagents": list(self._subagents.keys()),
            "sop_steps_ordered": [f"{s.order}:{s.step.subject}" for s in sorted_steps],
            "http_prefixes": list(self._http_routers.keys()),
        }

    # ==========================================================================
    # 四种多层次合成器（将已注册插件一键编译为不同形态的 AgentScope 2.0 运行时）
    # ==========================================================================
    def build_toolkit(self) -> Toolkit:
        """合成包含所有活跃插件 L1 工具、按需工具组、Skills 与 MCP 的统一 `Toolkit`."""
        return Toolkit(
            tools=list(self._basic_tools.values()),
            skills_or_loaders=list(self._skill_loaders.values()),
            mcps=list(self._mcp_clients.values()),
            tool_groups=[grp for _, grp in self._tool_groups.values()],
        )

    def get_ordered_middlewares(self) -> list[Any]:
        """按 `priority` 升序返回洋葱模型中间件列表."""
        return [
            item.middleware
            for item in sorted(
                self._middlewares.values(),
                key=lambda x: (x.priority, x.plugin_id, x.middleware_id),
            )
        ]

    def build_monolithic_agent(
        self,
        *,
        name: str,
        system_prompt: str,
        model: ChatModelBase,
        max_iters: int = 6,
    ) -> Agent:
        """合成形态 A：单智能体 + 渐进式 `ToolGroup`/`Skill` + 洋葱治理切面栈."""
        return Agent(
            name=name,
            system_prompt=system_prompt,
            model=model,
            toolkit=self.build_toolkit(),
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
            toolkit=Toolkit(skills_or_loaders=list(self._skill_loaders.values())),
            middlewares=self.get_ordered_middlewares(),
            react_config=ReActConfig(max_iters=6),
            injection_config=InjectionConfig(inject_runtime_state=False),
        )
        members = [member for _, member in self._subagents.values()]
        return TeamPipeline(leader=leader, members=members, reset_members=reset_members)

    def build_sop_engine(self) -> SOPEngine:
        """合成形态 C：将各插件贡献的 `SOPStep` 按里程碑序号组装为确定性 `SOPEngine`."""
        steps = [
            item.step
            for item in sorted(
                self._sop_steps.values(),
                key=lambda x: (x.order, x.plugin_id, x.step_id),
            )
        ]
        return SOPEngine(SOP(name="plugin_synthesized_sop", steps=steps))

    def build_fastapi_gateway(self, *, title: str = "AgentPlugin Unified Gateway") -> FastAPI:
        """合成形态 D：动态路由转发网关（支持插件热卸载后对应前缀立即返回 404，零残留）."""
        gateway = FastAPI(title=title, version="0.1.0")

        @gateway.get("/plugins/status")
        async def plugins_status() -> dict[str, Any]:
            return self.snapshot()

        # 为当前已注册路由挂载子应用，并注入活跃状态门禁以支持运行时热卸载立即生效
        for prefix, item in list(self._http_routers.items()):
            sub_app = FastAPI(title=f"plugin:{item.plugin_id}")
            bound_plugin_id = item.plugin_id
            bound_prefix = prefix

            @sub_app.middleware("http")
            async def _active_plugin_gate(
                request: Any,
                call_next: Any,
                _pid: str = bound_plugin_id,
                _pfx: str = bound_prefix,
            ) -> Any:
                if _pfx not in self._http_routers or _pid not in self._plugins:
                    from fastapi.responses import JSONResponse

                    return JSONResponse(
                        status_code=404,
                        content={"detail": f"Plugin '{_pid}' route '{_pfx}' has been hot-unloaded"},
                    )
                return await call_next(request)

            sub_app.include_router(item.router)
            gateway.mount(prefix, sub_app)

        @gateway.delete("/plugins/{plugin_id}")
        async def hot_unload_endpoint(plugin_id: str) -> dict[str, Any]:
            if plugin_id not in self._plugins:
                raise HTTPException(status_code=404, detail=f"Plugin '{plugin_id}' not active")
            revoked = await self.unload_plugin(plugin_id)
            return {"unloaded": plugin_id, "revoked_resources": revoked}

        return gateway
