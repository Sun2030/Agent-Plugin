"""`esp_knowledge_plugin` 入口：把现成仓库 `ESPAgent` 包装为多层次可插拔插件."""

from __future__ import annotations

from agentscope.sop import SOPStep
from agentscope.tool import ToolGroup
from fastapi import APIRouter

from agent_plugin.agents.risk_evaluator_agent import build_sop_or_goal_verifier_agent
from agent_plugin.integrations.esp_repo_bridge import (
    InMemoryKPlusKnowledgeAdapter,
    build_esp_knowledge_toolkit_from_repo,
    build_esp_middlewares_from_repo,
    build_esp_policy_specialist_agent,
)
from agent_plugin.microkernel import PluginContext


def register(ctx: PluginContext) -> None:
    adapter = InMemoryKPlusKnowledgeAdapter()
    esp_tk = build_esp_knowledge_toolkit_from_repo(adapter)
    esp_tools = list(esp_tk.tool_groups[0].tools)

    ctx.register_tool_group(
        ToolGroup(
            name="esp_knowledge",
            description="企服平台标准问答库与操作手册双路权威检索工具组（源自 ESPAgent）",
            instructions="涉及商务卡办理规则、额度政策、审批前提、对账单操作路径时优先激活本组。",
            tools=esp_tools,
        )
    )

    think_mw, precheck_mw = build_esp_middlewares_from_repo(
        user_raw_query="员工商务卡临时额度申请与生效规则",
        target_object="临时额度",
        evidence_corpus="提交申请后须经企业授权复核员审批通过方可实时生效；有效期最长不超过90天。",
    )
    ctx.register_middleware(think_mw, middleware_id="esp_think_strip", priority=80, propagate=False)
    ctx.register_middleware(precheck_mw, middleware_id="esp_draft_precheck", priority=90, propagate=False)

    ctx.register_subagent(
        lambda policies: build_esp_policy_specialist_agent(
            middlewares=policies, rag_adapter=adapter, name="esp_policy_expert"
        ),
        name="esp_policy_expert",
        description="商务卡政策与企服操作手册权威专家（ESPAgent），负责双路检索标准问答与审批前提。",
    )

    ctx.register_sop_step(
        lambda policies: SOPStep(
            subject="Step1_Policy_Verification",
            description="检索商务卡临时额度政策、有效期上限与复核员审批生效前提，输出权威政策依据编号。",
            executor=build_esp_policy_specialist_agent(
                middlewares=policies, rag_adapter=adapter, name="sop_esp_executor"
            ),
            verifier=build_sop_or_goal_verifier_agent(middlewares=policies, name="sop_policy_verifier"),
            max_attempts=2,
        ),
        step_id="policy_step",
        order=10,
    )

    router = APIRouter()

    @router.get("/info")
    async def esp_plugin_info() -> dict[str, object]:
        return {
            "plugin": ctx.plugin_id,
            "upstream_repo": "Sun2030/ESPAgent",
            "tools": [t.name for t in esp_tools],
        }

    ctx.register_http_router(router, prefix="/esp_kb")
