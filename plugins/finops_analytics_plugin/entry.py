"""`finops_analytics_plugin` 入口：挂载账单洞察与风控试算工具组、专职子智能体及 SOP 里程碑."""

from __future__ import annotations

from agentscope.sop import SOPStep
from agentscope.tool import ToolGroup
from fastapi import APIRouter

from agent_plugin.agents import (
    build_billing_analytics_agent,
    build_billing_tools,
    build_risk_evaluator_agent,
    build_risk_tools,
    build_sop_or_goal_verifier_agent,
)
from agent_plugin.microkernel import PluginContext


def register(ctx: PluginContext) -> None:
    billing_tools = build_billing_tools(include_generic_collision_tool=True)
    risk_tools = build_risk_tools(include_generic_collision_tool=True)

    ctx.register_tool_group(
        ToolGroup(
            name="finops_billing",
            description="企业商务卡实时账单汇总、异常交易检测与授信敞口风控试算工具组",
            instructions="需要核查具体企业(cornum)或持卡员工(employee_id)的实时消费金额与提额准入条件时激活。",
            tools=[*billing_tools, *risk_tools],
        )
    )

    ctx.register_subagent(
        lambda policies: build_billing_analytics_agent(middlewares=policies, name="billing_analyst"),
        name="billing_analyst",
        description="企业账单数据洞察专家，查询持卡人消费流水、额度使用率与企业剩余授信池。",
    )
    ctx.register_subagent(
        lambda policies: build_risk_evaluator_agent(middlewares=policies, name="risk_auditor"),
        name="risk_auditor",
        description="企业金融风控合规审计官，核验逾期红线、90天期限与授信敞口覆盖率。",
    )

    ctx.register_sop_step(
        lambda policies: SOPStep(
            subject="Step2_Billing_And_Risk_Audit",
            description="调取目标企业与员工实时账单及剩余授信池，完成提额风控准入校验。",
            executor=build_risk_evaluator_agent(middlewares=policies, name="sop_risk_executor"),
            verifier=build_sop_or_goal_verifier_agent(middlewares=policies, name="sop_risk_verifier"),
            max_attempts=2,
        ),
        step_id="risk_audit_step",
        order=20,
    )

    router = APIRouter()

    @router.get("/pool/{cornum}")
    async def get_credit_pool(cornum: str) -> dict[str, object]:
        return {
            "plugin": ctx.plugin_id,
            "cornum": cornum,
            "available_pool": 190000 if cornum == "CORP8801" else 0,
        }

    ctx.register_http_router(router, prefix="/finops")
