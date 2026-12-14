"""`workorder_hitl_plugin` 入口：挂载带人工确认（HITL）的工单写操作工具组、专职执行器与 SOP 收尾步骤."""

from __future__ import annotations

from agentscope.sop import SOPStep
from agentscope.tool import ToolGroup
from fastapi import APIRouter

from agent_plugin.agents import (
    WORKORDER_AUDIT_LOG,
    build_sop_or_goal_verifier_agent,
    build_workorder_action_agent,
    build_workorder_tools,
)
from agent_plugin.microkernel import PluginContext


def register(ctx: PluginContext) -> None:
    wo_tools = build_workorder_tools(require_human_confirm=True)
    ctx.register_tool_group(
        ToolGroup(
            name="workorder_ops",
            description="企服核心工作流写操作工具组（创建临时调额工单等，受 ACGS 与人工确认门禁双重保护）",
            instructions="仅在政策依据与风控试算全部通过后激活本组发起正式审批工单。",
            tools=wo_tools,
        )
    )

    ctx.register_subagent(
        lambda policies: build_workorder_action_agent(
            middlewares=policies, require_human_confirm=True, name="workorder_executor"
        ),
        name="workorder_executor",
        description="企服事务工单执行专员，提交临时调额申请工单（触发 HITL 人工确认）。",
    )

    ctx.register_sop_step(
        lambda policies: SOPStep(
            subject="Step3_WorkOrder_Submission",
            description="创建临时调额待复核工单并返回正式工单号与复核员审批提醒。",
            executor=build_workorder_action_agent(
                middlewares=policies,
                require_human_confirm=True,
                name="sop_workorder_executor",
            ),
            verifier=build_sop_or_goal_verifier_agent(middlewares=policies, name="sop_workorder_verifier"),
            max_attempts=2,
        ),
        step_id="workorder_step",
        order=30,
    )

    router = APIRouter()

    @router.get("/audit")
    async def list_audit_records() -> dict[str, object]:
        return {
            "plugin": ctx.plugin_id,
            "orders_count": len(WORKORDER_AUDIT_LOG),
            "orders": WORKORDER_AUDIT_LOG,
        }

    ctx.register_http_router(router, prefix="/workorders")
