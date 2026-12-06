"""受能力白名单与世代栅栏保护的插件上下文句柄 (`PluginContext`).

插件作者永远不会直接拿到宿主的内部可变字典，只能通过 `PluginContext` 暴露的受控接口注册：
- L1: `ToolBase` / `ToolGroup` / `Skill` 目录 / `MCPClient`
- L2: 带显式优先级 `priority` 的 `MiddlewareBase`（彻底消除切面顺序错乱隐患）
- L3: `TeamMember` 专职子智能体 / `SOPStepBase` 标准作业步骤
- L4: `fastapi.APIRouter` 子路由
"""

from __future__ import annotations

from copy import copy
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agentscope.agent import Agent
from agentscope.mcp import MCPClient
from agentscope.middleware import MiddlewareBase
from agentscope.pipeline import TeamMember
from agentscope.skill import LocalSkillLoader
from agentscope.sop import SOPStepBase
from agentscope.tool import ToolBase, ToolGroup

from .errors import CapabilityDeniedError, PluginConflictError, StalePluginContextError
from .ledger import Registration, TeardownLedger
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


@dataclass(frozen=True)
class RegisteredSOPStep:
    """带里程碑顺序号的 SOP 步骤注册记录."""

    plugin_id: str
    step_id: str
    order: int
    step: SOPStepBase


@dataclass(frozen=True)
class RegisteredHTTPRouter:
    """插件贡献的 FastAPI 子路由记录."""

    plugin_id: str
    prefix: str
    router: Any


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

    @property
    def plugin_id(self) -> str:
        return self.manifest.id

    def _guard(self, capability: PluginCapability) -> None:
        if not self._host.is_context_active(self.plugin_id, self.generation):
            raise StalePluginContextError(
                f"插件 '{self.plugin_id}' (gen={self.generation}) 已卸载或失效，禁止继续操作宿主资源"
            )
        if capability not in self.manifest.capabilities:
            raise CapabilityDeniedError(
                f"插件 '{self.plugin_id}' 未在 manifest.capabilities 中声明 '{capability}' 权限"
            )

    def _resolve_tool_name(self, tool: ToolBase, batch_seen: set[str] | None = None) -> ToolBase:
        """根据宿主的命名冲突策略处理跨插件或同批次同名工具."""
        policy = self._host.conflict_policy
        existing_owner = self._host.find_tool_owner(tool.name)
        in_batch = batch_seen is not None and tool.name in batch_seen
        if existing_owner is None and not in_batch:
            return tool
        owner_desc = existing_owner or self.plugin_id
        if policy == "error":
            raise PluginConflictError(
                f"工具名冲突：插件 '{self.plugin_id}' 尝试注册 '{tool.name}'，已被插件 '{owner_desc}' 占用"
            )
        if policy == "namespace":
            cloned = copy(tool)
            cloned.name = f"{self.plugin_id}__{tool.name}"
            return cloned
        # policy == "override"
        return tool

    def register_tool(self, tool: ToolBase) -> Registration:
        """注册单个基础工具（归入 `basic` 常驻组）."""
        self._guard("tools")
        resolved = self._resolve_tool_name(tool)
        key = (self.plugin_id, resolved.name)
        self._host._basic_tools[key] = resolved
        return self._ledger.record(
            "tool",
            resolved.name,
            lambda: self._host._basic_tools.pop(key, None),
        )

    def register_tool_group(self, group: ToolGroup) -> Registration:
        """注册按需激活的 `ToolGroup`（受内置元工具 `ResetTools` 动态开关控制）."""
        self._guard("tool_groups")
        if group.name in self._host._tool_groups and self._host.conflict_policy == "error":
            owner, _ = self._host._tool_groups[group.name]
            raise PluginConflictError(
                f"ToolGroup '{group.name}' 已被插件 '{owner}' 注册"
            )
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
        self._host._tool_groups[isolated_group.name] = (self.plugin_id, isolated_group)
        return self._ledger.record(
            "tool_group",
            isolated_group.name,
            lambda: self._host._tool_groups.pop(isolated_group.name, None),
        )

    def register_skill_dir(self, directory: str | Path, *, scan_subdir: bool = True) -> Registration:
        """注册包含 `SKILL.md` 的本地技能包目录（通过 `LocalSkillLoader` + `SkillViewer` 渐进暴露）."""
        self._guard("skills")
        resolved_dir = Path(directory)
        if not resolved_dir.is_absolute() and self.plugin_dir is not None:
            resolved_dir = (self.plugin_dir / resolved_dir).resolve()
        loader = LocalSkillLoader(directory=str(resolved_dir), scan_subdir=scan_subdir)
        key = f"{self.plugin_id}:{resolved_dir}"
        self._host._skill_loaders[key] = loader
        return self._ledger.record(
            "skill_dir",
            str(resolved_dir.name),
            lambda: self._host._skill_loaders.pop(key, None),
        )

    def register_mcp_client(self, client: MCPClient) -> Registration:
        """注册外部 MCP 客户端（在卸载时若处于已连接状态将自动优雅关闭连接）."""
        self._guard("mcps")
        key = f"{self.plugin_id}:{client.name}"
        self._host._mcp_clients[key] = client

        async def _cleanup() -> None:
            removed = self._host._mcp_clients.pop(key, None)
            if removed is not None and removed.is_stateful and removed.is_connected:
                await removed.close()

        return self._ledger.record("mcp", client.name, _cleanup)

    def register_middleware(
        self,
        middleware: MiddlewareBase,
        *,
        middleware_id: str,
        priority: int = 100,
    ) -> Registration:
        """注册横切治理中间件，`priority` 越小越处于洋葱模型最外层（如安全门禁设为 10，清洗设为 90）."""
        self._guard("middlewares")
        key = f"{self.plugin_id}:{middleware_id}"
        entry = RegisteredMiddleware(
            plugin_id=self.plugin_id,
            middleware_id=middleware_id,
            priority=priority,
            middleware=middleware,
        )
        self._host._middlewares[key] = entry
        return self._ledger.record(
            "middleware",
            middleware_id,
            lambda: self._host._middlewares.pop(key, None),
        )

    def register_subagent(self, agent: Agent, *, description: str) -> Registration:
        """注册专职子智能体（在 `TeamPipeline` 中自动暴露为 Leader 的 `TeamAssign` 可委派成员）."""
        self._guard("subagents")
        if agent.name in self._host._subagents and self._host.conflict_policy == "error":
            owner, _ = self._host._subagents[agent.name]
            raise PluginConflictError(
                f"专职子智能体 '{agent.name}' 已被插件 '{owner}' 占用"
            )
        member = TeamMember(agent=agent, description=description)
        self._host._subagents[agent.name] = (self.plugin_id, member)
        return self._ledger.record(
            "subagent",
            agent.name,
            lambda: self._host._subagents.pop(agent.name, None),
        )

    def register_sop_step(
        self,
        step: SOPStepBase,
        *,
        step_id: str,
        order: int = 100,
    ) -> Registration:
        """注册标准作业程序（`SOP`）里程碑步骤."""
        self._guard("sop_steps")
        key = f"{self.plugin_id}:{step_id}"
        self._host._sop_steps[key] = RegisteredSOPStep(
            plugin_id=self.plugin_id,
            step_id=step_id,
            order=order,
            step=step,
        )
        return self._ledger.record(
            "sop_step",
            step_id,
            lambda: self._host._sop_steps.pop(key, None),
        )

    def register_http_router(self, router: APIRouter, *, prefix: str) -> Registration:
        """注册应用层 FastAPI 子路由."""
        self._guard("http_routes")
        norm_prefix = "/" + prefix.strip("/")
        if norm_prefix in self._host._http_routers and self._host.conflict_policy == "error":
            existing = self._host._http_routers[norm_prefix]
            raise PluginConflictError(
                f"HTTP 路由前缀 '{norm_prefix}' 已被插件 '{existing.plugin_id}' 占用"
            )
        self._host._http_routers[norm_prefix] = RegisteredHTTPRouter(
            plugin_id=self.plugin_id,
            prefix=norm_prefix,
            router=router,
        )
        return self._ledger.record(
            "http_router",
            norm_prefix,
            lambda: self._host._http_routers.pop(norm_prefix, None),
        )
