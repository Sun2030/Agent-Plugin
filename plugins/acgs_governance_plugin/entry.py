"""`acgs_governance_plugin` 入口：将外部开源仓库 `agentscope-acgs` 挂载在洋葱模型最外层 (`priority=10`)."""

from __future__ import annotations

from fastapi import APIRouter

from agent_plugin.integrations.acgs_repo_bridge import (
    build_enterprise_acgs_constitution,
    build_enterprise_acgs_middleware,
)
from agent_plugin.microkernel import PluginContext


def register(ctx: PluginContext) -> None:
    constitution = build_enterprise_acgs_constitution()
    acgs_mw = build_enterprise_acgs_middleware(
        agent_id="plugin_host_agent",
        on_review="ask",
        constitution=constitution,
    )
    ctx.register_middleware(acgs_mw, middleware_id="acgs_constitution_guard", priority=10)

    router = APIRouter()

    @router.get("/rules")
    async def list_constitution_rules() -> dict[str, object]:
        return {
            "plugin": ctx.plugin_id,
            "upstream_repo": "acgs-ai/agentscope-acgs",
            "constitution_name": constitution.name,
            "rule_ids": [r.id for r in constitution.rules],
        }

    ctx.register_http_router(router, prefix="/governance")
