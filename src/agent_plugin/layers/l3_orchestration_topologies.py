"""【L3 专职智能体编排层组合】`TeamPipeline` vs `GoalPipeline` vs `SOPEngine` 三大拓扑实证.

将现成仓库 `ESPAgent` 政策专家与 3 个自研专职功能智能体（账单分析、风控审计、工单执行）在进程内按三种拓扑组合：
1. 拓扑 3A（星型主从委派 `TeamPipeline`）：
   - 验证同轮多成员并发扇出（`esp_policy_expert` + `billing_analyst` + `risk_auditor` 并行执行）；
   - 验证上下文物理隔离（Leader 上下文仅含汇总结果，不被成员内部多跳工具链污染）；
   - 验证跨层级 HITL 穿透路由（子成员 `workorder_executor` 触发 `RequireUserConfirmEvent` 挂起全队，
     外部回传 `UserConfirmResultEvent` 按 `reply_id` 精准唤醒子成员完成工单落库！）。
2. 拓扑 3B（生成-核验对抗闭环 `GoalPipeline`）：
   - 首轮草稿故意漏写「复核员审批通过方可实时生效」，独立 Verifier 检出打回（`fail`），二轮精准修复收敛（`pass`）。
3. 拓扑 3C（确定性里程碑状态机 `SOPEngine`）：
   - 三步里程碑（政策核验 -> 账务风控联审 -> 工单提报）严格顺序交接 `<handover>`，支持全状态持久化导出。
"""

from __future__ import annotations

from typing import Any

from agentscope.agent import Agent, InjectionConfig, ReActConfig
from agentscope.event import (
    ConfirmResult,
    CustomEvent,
    ReplyEndEvent,
    RequireUserConfirmEvent,
    TextBlockDeltaEvent,
    UserConfirmResultEvent,
)
from agentscope.message import UserMsg
from agentscope.permission import PermissionMode
from agentscope.pipeline import GoalPipeline, TeamMember, TeamPipeline
from agentscope.sop import SOP, SOPEngine, SOPPhase, SOPStep

from agent_plugin.agents import (
    WORKORDER_AUDIT_LOG,
    build_billing_analytics_agent,
    build_risk_evaluator_agent,
    build_sop_or_goal_verifier_agent,
    build_workorder_action_agent,
)
from agent_plugin.integrations import build_esp_policy_specialist_agent
from agent_plugin.models.deterministic_react_model import (
    PlannedStep,
    ReplayableReActChatModel,
    ToolCallSpec,
    collect_tool_results,
    extract_all_text,
)


async def run_l3_exploration() -> dict[str, Any]:
    WORKORDER_AUDIT_LOG.clear()

    # ==================================================================
    # 拓扑 3A：TeamPipeline（并发扇出 + 上下文隔离 + 子智能体 HITL 确认穿透）
    # ==================================================================
    def _leader_planner(messages: list[Any], _tools: Any, _tc: Any, idx: int) -> PlannedStep:
        results = collect_tool_results(messages)
        if idx == 0:
            # 第一跳：向 3 个只读专职智能体同时发起并发委派
            return PlannedStep(
                thinking="并行委派政策专家、账单专家与风控专家收集提额前置条件。",
                tool_calls=[
                    ToolCallSpec(
                        name="TeamAssign",
                        arguments={
                            "member": "esp_policy_expert",
                            "prompt": "核查企业管理员为员工申请商务卡临时额度至5万的操作路径、期限上限与审批生效前提。",
                        },
                    ),
                    ToolCallSpec(
                        name="TeamAssign",
                        arguments={
                            "member": "billing_analyst",
                            "prompt": "查询企业 CORP8801 员工 EMP_ZHANG(张伟) 当月账单、逾期金额与企业剩余授信池。",
                        },
                    ),
                    ToolCallSpec(
                        name="TeamAssign",
                        arguments={
                            "member": "risk_auditor",
                            "prompt": "测算固定额度20000提至50000（企业可用池190000，逾期0，30天）的风控准入结果。",
                        },
                    ),
                ],
            )
        if len(results) == 3:
            # 第二跳：三方前置核查通过，委派写操作工单专员（将触发 HITL 人工确认）
            return PlannedStep(
                thinking="政策与风控均通过，委派工单执行专员发起待复核调额工单。",
                tool_calls=[
                    ToolCallSpec(
                        name="TeamAssign",
                        arguments={
                            "member": "workorder_executor",
                            "prompt": "为 CORP8801 员工 EMP_ZHANG 提交临时额度调整至 50000 元（30天）工单。",
                        },
                    )
                ],
            )
        return PlannedStep(
            text=(
                "【超级助理协同办结】已完成政策核验、实时账单对账、风控压力测算及工单创建：\n"
                f"- 子智能体协同回执数：{len(results)}\n"
                f"- 最新工单状态：{results[-1][2]}\n"
                "- 生效提醒：须经企业授权复核员登录企服平台审批通过方可实时生效。"
            )
        )

    leader_model = ReplayableReActChatModel(model_name="team-leader-qwen3", planner=_leader_planner, stream=False)
    leader = Agent(
        name="super_concierge_leader",
        system_prompt="你是企业商务卡超级总控助理，通过 TeamAssign 协同专职团队成员完成复合任务。",
        model=leader_model,
        react_config=ReActConfig(max_iters=6),
        injection_config=InjectionConfig(inject_runtime_state=False),
    )

    esp_member = build_esp_policy_specialist_agent(name="esp_policy_expert")
    billing_member = build_billing_analytics_agent(name="billing_analyst")
    risk_member = build_risk_evaluator_agent(name="risk_auditor")
    wo_member = build_workorder_action_agent(require_human_confirm=True, name="workorder_executor")
    wo_member.state.permission_context.mode = PermissionMode.DEFAULT

    team = TeamPipeline(
        leader=leader,
        members=[
            TeamMember(agent=esp_member, description="ESPAgent 商务卡制度与操作手册专家"),
            TeamMember(agent=billing_member, description="企业实时消费账单与授信池数据分析专家"),
            TeamMember(agent=risk_member, description="四维硬风控敞口测算与合规审计专家"),
            TeamMember(agent=wo_member, description="企服核心工作流工单提交执行专员"),
        ],
        reset_members=False,  # 保留成员状态以便实验后测量上下文隔离度
    )

    parked_confirm_event: RequireUserConfirmEvent | None = None
    phase1_events: list[str] = []
    async for ev in team.reply_stream(
        UserMsg(name="corp_admin", content="请帮员工张伟(EMP_ZHANG)核查账单并申请将临时额度调至5万元（30天）")
    ):
        phase1_events.append(type(ev).__name__)
        if isinstance(ev, RequireUserConfirmEvent):
            parked_confirm_event = ev

    assert parked_confirm_event is not None, "workorder_executor 应当触发 RequireUserConfirmEvent 挂起流水线"

    # 人工点击“确认放行”，将 UserConfirmResultEvent 送回 TeamPipeline，验证按 reply_id 精准路由恢复！
    phase2_events: list[str] = []
    async for ev in team.reply_stream(
        UserConfirmResultEvent(
            reply_id=parked_confirm_event.reply_id,
            confirm_results=[
                ConfirmResult(confirmed=True, tool_call=tc)
                for tc in parked_confirm_event.tool_calls
            ],
        )
    ):
        phase2_events.append(type(ev).__name__)

    leader_final_msg = leader.state.context[-1].get_text_content()
    member_total_context_msgs = (
        len(esp_member.state.context)
        + len(billing_member.state.context)
        + len(risk_member.state.context)
        + len(wo_member.state.context)
    )

    # ==================================================================
    # 拓扑 3B：GoalPipeline（Executor 首轮漏写审批前提 -> Verifier 打回 -> 二轮修复通过）
    # ==================================================================
    def _goal_executor_planner(messages: list[Any], tools: list[dict] | None, _tc: Any, idx: int) -> PlannedStep:
        text = extract_all_text(messages)
        available = {t["function"]["name"] for t in (tools or []) if "function" in t}
        remediation_requested = "合规打回" in text

        if "GenerateStructuredOutput" in available:
            if not remediation_requested:
                # 故意生成一份遗漏“复核员审批”与“授信池数据”的残缺报告
                return PlannedStep(
                    tool_calls=[
                        ToolCallSpec(
                            name="GenerateStructuredOutput",
                            arguments={
                                "report": "管理员进入【卡片管理->额度管理】为张伟填写5万元临时额度提交即可马上生效。"
                            },
                        )
                    ]
                )
            return PlannedStep(
                tool_calls=[
                    ToolCallSpec(
                        name="GenerateStructuredOutput",
                        arguments={
                            "report": (
                                "已依据 STD-QA-TEMP-LIMIT-001 核对企业剩余可用授信池 ¥190,000（30天<=90天上限）："
                                "管理员在【卡片管理->额度管理->临时额度调整】提交后，须经企业授权复核员审批通过方可实时生效。"
                            )
                        },
                    )
                ]
            )

        if not remediation_requested:
            return PlannedStep(text="初稿：提交5万元临时额度申请即可生效。")
        return PlannedStep(
            text="修正终稿：核对企业剩余授信池 ¥190,000 后提交申请，须经企业授权复核员审批通过方可实时生效。"
        )

    goal_executor = Agent(
        name="draft_executor",
        system_prompt="负责起草客户答复并提交合规终审。",
        model=ReplayableReActChatModel(planner=_goal_executor_planner, stream=False),
        react_config=ReActConfig(max_iters=3),
        injection_config=InjectionConfig(inject_runtime_state=False),
    )
    goal_verifier = build_sop_or_goal_verifier_agent(name="goal_compliance_verifier")
    goal_pipeline = GoalPipeline(executor=goal_executor, verifier=goal_verifier, max_iters=3)

    goal_reply_ends = 0
    async for ev in goal_pipeline.reply_stream(
        UserMsg(name="user", content="告诉我给张伟调5万临时额度的完整指引")
    ):
        if isinstance(ev, ReplyEndEvent):
            goal_reply_ends += 1

    # ==================================================================
    # 拓扑 3C：SOPEngine（三步里程碑跨 Agent `<handover>` 确定性状态机）
    # ==================================================================
    sop = SOP(
        name="enterprise_temp_limit_sop",
        steps=[
            SOPStep(
                subject="Milestone1_Policy",
                description="检索 ESPAgent 双路政策依据",
                executor=build_esp_policy_specialist_agent(name="sop_m1_esp"),
                verifier=build_sop_or_goal_verifier_agent(name="sop_v1"),
            ),
            SOPStep(
                subject="Milestone2_Risk",
                description="基于前序政策约束执行敞口风控试算",
                executor=build_risk_evaluator_agent(name="sop_m2_risk"),
                verifier=build_sop_or_goal_verifier_agent(name="sop_v2"),
            ),
            SOPStep(
                subject="Milestone3_WorkOrder",
                description="创建待复核调额工单",
                executor=build_workorder_action_agent(require_human_confirm=False, name="sop_m3_wo"),
                verifier=build_sop_or_goal_verifier_agent(name="sop_v3"),
            ),
        ]
    )
    sop_engine = SOPEngine(sop)
    sop_milestones: list[dict[str, Any]] = []
    async for ev in sop_engine.reply_stream(
        UserMsg(name="corp_admin", content="按标准SOP办理 CORP8801 张伟 50000 元临时提额")
    ):
        if isinstance(ev, CustomEvent) and ev.name in ("SOP_STEP_STARTED", "SOP_STEP_ENDED"):
            sop_milestones.append({"event": ev.name, **ev.value})
        elif isinstance(ev, TextBlockDeltaEvent):
            pass

    assert sop_engine.phase == SOPPhase.COMPLETED

    return {
        "layer": "L3_Multi_Agent_Orchestration_Topologies",
        "team_pipeline": {
            "parallel_fanout_members": ["esp_policy_expert", "billing_analyst", "risk_auditor"],
            "hitl_parked_on_tool": parked_confirm_event.tool_calls[0].name,
            "hitl_resumed_and_order_created": len(WORKORDER_AUDIT_LOG) >= 1,
            "leader_context_msg_count": len(leader.state.context),
            "isolated_members_total_msg_count": member_total_context_msgs,
            "leader_final_summary": leader_final_msg,
        },
        "goal_pipeline": {
            "iterations_used": goal_pipeline._iters,
            "total_agent_turns": goal_reply_ends,
            "converged_final_report": (
                (goal_executor.state.reply_context.structured_output or {}).get("report", "")
            ),
        },
        "sop_engine": {
            "final_phase": sop_engine.phase.value,
            "milestone_events": sop_milestones,
            "serialized_step_phases": [s.phase.value for s in sop_engine.state.steps],
        },
    }
