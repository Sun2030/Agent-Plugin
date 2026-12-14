"""Trusted plugins register into private, per-generation contribution tables."""

from __future__ import annotations

from collections.abc import Callable
from copy import copy
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agentscope.agent import Agent
from agentscope.mcp import MCPClient
from agentscope.middleware import MiddlewareBase
from agentscope.skill import LocalSkillLoader
from agentscope.sop import SOPStepBase
from agentscope.tool import ToolBase, ToolGroup
from fastapi import FastAPI

from .errors import CapabilityDeniedError, PluginConflictError, StalePluginContextError
from .ledger import CleanupCallback, Registration, TeardownLedger
from .manifest import PluginCapability, PluginManifest

if TYPE_CHECKING:
    from fastapi import APIRouter

    from .host import AgentPluginHost


@dataclass(frozen=True)
class RegisteredMiddleware:
    """带洋葱圈层优先级（数值越小越靠外层包裹）的中间件注册记录."""

    plugin_id: str
    middleware_id: str
    priority: int
    middleware: MiddlewareBase
    propagate: bool


@dataclass(frozen=True)
class RegisteredSOPStep:
    """带里程碑顺序号的 SOP 步骤注册记录."""

    plugin_id: str
    step_id: str
    order: int
    step: SOPStepBase | Callable[[list[MiddlewareBase]], SOPStepBase]


@dataclass(frozen=True)
class RegisteredHTTPRouter:
    """插件贡献的 FastAPI 子路由记录."""

    plugin_id: str
    prefix: str
    router: Any


@dataclass
class Contributions:
    basic_tools: dict[tuple[str, str], ToolBase] = field(default_factory=dict)
    tool_groups: dict[str, tuple[str, ToolGroup]] = field(default_factory=dict)
    skill_loaders: dict[str, LocalSkillLoader] = field(default_factory=dict)
    mcp_clients: dict[str, MCPClient] = field(default_factory=dict)
    middlewares: dict[str, RegisteredMiddleware] = field(default_factory=dict)
    subagents: dict[str, tuple[Agent | Callable, str]] = field(default_factory=dict)
    sop_steps: dict[str, RegisteredSOPStep] = field(default_factory=dict)
    http_routers: dict[str, RegisteredHTTPRouter] = field(default_factory=dict)

    def merge(self, other: Contributions) -> None:
        for attr in fields(self):
            target = getattr(self, attr.name)
            additions = getattr(other, attr.name)
            if common := target.keys() & additions.keys():
                raise PluginConflictError(f"{attr.name} 重复注册: {common}")
            target.update(additions)

    def tool_names(self) -> set[str]:
        return {name for _, name in self.basic_tools} | {
            t.name for _, group in self.tool_groups.values() for t in group.tools
        }


class PluginContext:
    """面向单个插件世代的最小权限受控上下文."""

    def __init__(
        self,
        *,
        host: AgentPluginHost,
        manifest: PluginManifest,
        plugin_dir: Path | None,
        generation: int,
        ledger: TeardownLedger,
    ) -> None:
        self._host = host
        self.manifest = manifest
        self.plugin_dir = plugin_dir
        self.generation = generation
        self._ledger = ledger
        self.resources = Contributions()
        self._registering = True

    @property
    def plugin_id(self) -> str:
        return self.manifest.id

    def _guard(self, capability: PluginCapability) -> None:
        if not self._registering and not self._host.is_context_active(self.plugin_id, self.generation):
            raise StalePluginContextError(
                f"插件 '{self.plugin_id}' (gen={self.generation}) 已卸载或失效，禁止继续操作宿主资源"
            )
        if capability not in self.manifest.capabilities:
            raise CapabilityDeniedError(
                f"插件 '{self.plugin_id}' 未在 manifest.capabilities 中声明 '{capability}' 权限"
            )

        if not self._registering:
            raise StalePluginContextError("注册窗口已关闭，更新能力需发布新世代")

    def on_teardown(self, resource_id: str, release: CleanupCallback) -> Registration:
        """Register a plugin-owned client or pool as soon as it has opened."""
        if not self._registering:
            raise StalePluginContextError("注册窗口已关闭")
        return self._ledger.record("resource", resource_id, release)

    def _resolve_tool_name(self, tool: ToolBase, batch_seen: set[str] | None = None) -> ToolBase:
        used = self.resources.tool_names() | (batch_seen or set()) | {"Skill", "reset_tools", "TeamAssign"}

        def taken(name: str) -> bool:
            return name in used or self._host.find_tool_owner(name, exclude=self.plugin_id) is not None

        if not taken(tool.name):
            return tool
        if self._host.conflict_policy != "namespace":
            raise PluginConflictError(f"工具名冲突: {tool.name}")
        cloned = copy(tool)
        base = f"{self.plugin_id}__{tool.name}"
        cloned.name = base
        index = 2
        while taken(cloned.name):
            cloned.name = f"{base}_{index}"
            index += 1
        return cloned

    @staticmethod
    def _check(table, key):
        if key in table:
            raise PluginConflictError(f"重复注册: {key}")

    def register_tool(self, tool: ToolBase) -> Registration:
        """注册单个基础工具（归入 `basic` 常驻组）."""
        self._guard("tools")
        resolved = self._resolve_tool_name(tool)
        key = (self.plugin_id, resolved.name)
        self.resources.basic_tools[key] = resolved
        return self._ledger.record(
            "tool",
            resolved.name,
            lambda: self.resources.basic_tools.pop(key, None),
        )

    def register_tool_group(self, group: ToolGroup) -> Registration:
        """注册按需激活的 `ToolGroup`（受内置元工具 `ResetTools` 动态开关控制）."""
        self._guard("tool_groups")
        self._check(self.resources.tool_groups, group.name)
        if group.name == "basic":
            raise PluginConflictError("basic 是保留组名")
        if group.mcps or group.skills_or_loaders:
            raise CapabilityDeniedError("请分别通过 register_mcp_client / register_skill_dir 注册")
        batch_seen: set[str] = set()
        resolved_tools: list[ToolBase] = []
        for t in group.tools:
            rt = self._resolve_tool_name(t, batch_seen=batch_seen)
            batch_seen.add(rt.name)
            resolved_tools.append(rt)
        isolated_group = ToolGroup(
            name=group.name,
            description=group.description,
            instructions=group.instructions,
            tools=resolved_tools,
            skills_or_loaders=group.skills_or_loaders,
            mcps=group.mcps,
        )
        self.resources.tool_groups[isolated_group.name] = (self.plugin_id, isolated_group)
        return self._ledger.record(
            "tool_group",
            isolated_group.name,
            lambda: self.resources.tool_groups.pop(isolated_group.name, None),
        )

    def register_skill_dir(self, directory: str | Path, *, scan_subdir: bool = True) -> Registration:
        """注册包含 `SKILL.md` 的本地技能包目录（通过 `LocalSkillLoader` + `SkillViewer` 渐进暴露）."""
        self._guard("skills")
        resolved_dir = Path(directory)
        if not resolved_dir.is_absolute() and self.plugin_dir is not None:
            resolved_dir = (self.plugin_dir / resolved_dir).resolve()
        loader = LocalSkillLoader(directory=str(resolved_dir), scan_subdir=scan_subdir)
        key = f"{self.plugin_id}:{resolved_dir}"
        self._check(self.resources.skill_loaders, key)
        self.resources.skill_loaders[key] = loader
        return self._ledger.record(
            "skill_dir",
            str(resolved_dir.name),
            lambda: self.resources.skill_loaders.pop(key, None),
        )

    def register_mcp_client(self, client: MCPClient) -> Registration:
        """注册外部 MCP 客户端（在卸载时若处于已连接状态将自动优雅关闭连接）."""
        self._guard("mcps")
        key = f"{self.plugin_id}:{client.name}"
        self._check(self.resources.mcp_clients, key)
        self.resources.mcp_clients[key] = client

        async def _cleanup() -> None:
            removed = self.resources.mcp_clients.pop(key, None)
            if removed is not None and removed.is_stateful and removed.is_connected:
                await removed.close()

        return self._ledger.record("mcp", client.name, _cleanup)

    def register_middleware(
        self,
        middleware: MiddlewareBase,
        *,
        middleware_id: str,
        priority: int = 100,
        propagate: bool = True,
    ) -> Registration:
        """注册横切治理中间件，`priority` 越小越处于洋葱模型最外层（如安全门禁设为 10，清洗设为 90）."""
        self._guard("middlewares")
        key = f"{self.plugin_id}:{middleware_id}"
        entry = RegisteredMiddleware(
            plugin_id=self.plugin_id,
            middleware_id=middleware_id,
            priority=priority,
            middleware=middleware,
            propagate=propagate,
        )
        self._check(self.resources.middlewares, key)
        self.resources.middlewares[key] = entry
        return self._ledger.record(
            "middleware",
            middleware_id,
            lambda: self.resources.middlewares.pop(key, None),
        )

    def register_subagent(
        self,
        agent: Agent | Callable[[list[MiddlewareBase]], Agent],
        *,
        description: str,
        name: str | None = None,
    ) -> Registration:
        """A factory receives the inherited policy chain and creates session-local state."""
        self._guard("subagents")
        key = agent.name if isinstance(agent, Agent) else name
        if not key:
            raise ValueError("成员工厂必须声明 name")
        self._check(self.resources.subagents, key)
        self.resources.subagents[key] = (agent, description)
        return self._ledger.record("subagent", key, lambda: self.resources.subagents.pop(key, None))

    def register_sop_step(
        self,
        step: SOPStepBase | Callable[[list[MiddlewareBase]], SOPStepBase],
        *,
        step_id: str,
        order: int = 100,
    ) -> Registration:
        """注册标准作业程序（`SOP`）里程碑步骤."""
        self._guard("sop_steps")
        key = f"{self.plugin_id}:{step_id}"
        self._check(self.resources.sop_steps, key)
        self.resources.sop_steps[key] = RegisteredSOPStep(
            plugin_id=self.plugin_id,
            step_id=step_id,
            order=order,
            step=step,
        )
        return self._ledger.record(
            "sop_step",
            step_id,
            lambda: self.resources.sop_steps.pop(key, None),
        )

    def register_http_router(self, router: APIRouter, *, prefix: str) -> Registration:
        """注册应用层 FastAPI 子路由."""
        self._guard("http_routes")
        norm_prefix = "/" + prefix.strip("/")
        self._check(self.resources.http_routers, norm_prefix)
        if not norm_prefix[1:].isidentifier() or norm_prefix == "/plugins":
            raise PluginConflictError(f"需使用独立的单段路由前缀: {norm_prefix}")
        app = FastAPI(title=self.plugin_id, docs_url=None, redoc_url=None, openapi_url=None)
        app.include_router(router)
        self.resources.http_routers[norm_prefix] = RegisteredHTTPRouter(
            plugin_id=self.plugin_id,
            prefix=norm_prefix,
            router=app,
        )
        return self._ledger.record(
            "http_router",
            norm_prefix,
            lambda: self.resources.http_routers.pop(norm_prefix, None),
        )
