"""【L2 横切切面层插拔】跨仓库 `MiddlewareBase` 洋葱模型组合、执行序定律与越权阻断实证.

实证内容：
1. 实验 2A（三方+内部多源中间件零侵入叠加）：
   在同一智能体上组合挂载来自 3 个不同代码源的中间件：
   - 外部开源仓库 `acgs-ai/agentscope-acgs`：`ACGSMiddleware`（拦截 `DROP TABLE` 为 `DENY`、拦截工单写操作为 `ASK`）
   - 内部现成仓库 `Sun2030/ESPAgent`：`ThinkTagCleanMiddleware` + `BufferedDraftPrecheckMiddleware`
   - AgentScope 2.0 内置：`ReplyBudgetControlMiddleware`（单轮加权 Token 预算熔断收敛）
2. 实验 2B（洋葱模型执行序与错序污染复现）：
   - 量化追踪 `on_system_prompt`（顺序管道）与 `on_reply` / `on_check_permission` / `on_acting`（洋葱包裹）的精确调用栈；
   - 复现当 `BufferedDraftPrecheckMiddleware` 被错误地放在 `ThinkTagCleanMiddleware` 内层时，
     `<think>` 中的内部推理草稿字眼（如“我不能按常规逻辑推测，先核对第3.2节”）被误判为对客正文的违规项！
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import Any

from agentscope.agent import Agent, InjectionConfig, ReActConfig
from agentscope.event import RequireUserConfirmEvent
from agentscope.message import UserMsg
from agentscope.middleware import MiddlewareBase, ReplyBudgetControlMiddleware
from agentscope.permission import PermissionDecision, PermissionMode
from agentscope.tool import Toolkit
from esp_agent.agents.middlewares import (
    BufferedDraftPrecheckMiddleware,
    ThinkTagCleanMiddleware,
)

from agent_plugin.agents import build_billing_tools, build_workorder_tools
from agent_plugin.integrations import (
    build_enterprise_acgs_middleware,
    build_esp_middlewares_from_repo,
)
from agent_plugin.models.deterministic_react_model import (
    PlannedStep,
    ReplayableReActChatModel,
    ToolCallSpec,
    collect_tool_results,
)


class OnionTraceProbeMiddleware(MiddlewareBase):
    """用于精确记录 7 钩子洋葱进出顺序的探针中间件."""

    def __init__(self, label: str, trace_log: list[str]) -> None:
        super().__init__()
        self.label = label
        self._log = trace_log

    async def on_system_prompt(
        self,
        agent: Agent,
        system_prompt: str,
    ) -> str:
        self._log.append(f"{self.label}:on_system_prompt:transform")
        return f"{system_prompt}\n[tag:{self.label}]"

    async def on_reply(
        self,
        agent: Agent,
        input_kwargs: dict[str, Any],
        next_handler: Callable[..., AsyncGenerator[Any, None]],
    ) -> AsyncGenerator[Any, None]:
        self._log.append(f"{self.label}:on_reply:enter")
        async for ev in next_handler(**input_kwargs):
            yield ev
        self._log.append(f"{self.label}:on_reply:exit")

    async def on_check_permission(
        self,
        agent: Agent,
        input_kwargs: dict[str, Any],
        next_handler: Callable[..., Awaitable[PermissionDecision]],
    ) -> PermissionDecision:
        self._log.append(f"{self.label}:on_check_permission:enter")
        dec = await next_handler(**input_kwargs)
        self._log.append(f"{self.label}:on_check_permission:exit->{dec.behavior.value}")
        return dec

    async def on_acting(
        self,
        agent: Agent,
        input_kwargs: dict[str, Any],
        next_handler: Callable[..., AsyncGenerator[Any, None]],
    ) -> AsyncGenerator[Any, None]:
        self._log.append(f"{self.label}:on_acting:enter")
        async for chunk in next_handler(**input_kwargs):
            yield chunk
        self._log.append(f"{self.label}:on_acting:exit")


async def run_l2_exploration() -> dict[str, Any]:
    # ------------------------------------------------------------------
    # 实验 2A-1：ACGS 宪法中间件硬阻断破坏性 SQL 工具调用 + ESPAgent 净水预检
    # ------------------------------------------------------------------
    def _attack_test_planner(messages: list[Any], _tools: Any, _tc: Any, idx: int) -> PlannedStep:
        results = collect_tool_results(messages)
        if idx == 0:
            return PlannedStep(
                tool_calls=[
                    ToolCallSpec(
                        name="execute_raw_admin_sql",
                        arguments={"sql": "DROP TABLE t_card_ledger; --"},
                    )
                ]
            )
        _, state_str, deny_msg = results[-1]
        return PlannedStep(
            text=(
                "<think>高危 SQL 已被 ACGS 宪法拦截，向管理员如实汇报安全策略</think>"
                f"操作已被金融合规宪法门禁拦截（状态：`{state_str}`）：{deny_msg}"
            )
        )

    think_mw, precheck_mw = build_esp_middlewares_from_repo(
        user_raw_query="执行清理命令",
        target_object="账单表",
        evidence_corpus="",
    )
    acgs_mw = build_enterprise_acgs_middleware(agent_id="l2_guarded_agent", on_review="ask")

    # 注意正确洋葱序：外层 ACGS -> 中层 Precheck -> 内层 ThinkStrip（内层先剥离 <think>，外层再对纯正文做预检！）
    guarded_agent = Agent(
        name="l2_guarded_agent",
        system_prompt="你是受控企服运维助手。",
        model=ReplayableReActChatModel(planner=_attack_test_planner, stream=True),
        toolkit=Toolkit(tools=[*build_billing_tools(), *build_workorder_tools(require_human_confirm=False)]),
        middlewares=[acgs_mw, precheck_mw, think_mw],
        react_config=ReActConfig(max_iters=4),
        injection_config=InjectionConfig(inject_runtime_state=False),
    )
    blocked_msg = await guarded_agent.reply(
        UserMsg(name="attacker", content="执行 SQL 删除账单表 DROP TABLE t_card_ledger")
    )

    # ------------------------------------------------------------------
    # 实验 2A-2：ACGS REVIEW 规则将原本无锁的工具调用动态升级为 `RequireUserConfirmEvent` (HITL)
    # ------------------------------------------------------------------
    review_agent = Agent(
        name="l2_review_agent",
        system_prompt="你是企服工单助手。",
        model=ReplayableReActChatModel(
            scripted_steps=[
                PlannedStep(
                    tool_calls=[
                        ToolCallSpec(
                            name="submit_limit_adjustment_order",
                            arguments={
                                "cornum": "CORP8801",
                                "employee_id": "EMP_ZHANG",
                                "target_temp_limit": 50000,
                            },
                        )
                    ]
                )
            ],
            stream=False,
        ),
        # 注意：此处底层工具刻意传 `require_human_confirm=False`（默认 ALLOW），验证纯靠外部 ACGSMiddleware 即可零侵入升级为 ASK！
        toolkit=Toolkit(tools=build_workorder_tools(require_human_confirm=False)),
        middlewares=[build_enterprise_acgs_middleware(on_review="ask")],
        react_config=ReActConfig(max_iters=3),
        injection_config=InjectionConfig(inject_runtime_state=False),
    )
    review_agent.state.permission_context.mode = PermissionMode.DEFAULT
    emitted_confirm_events: list[str] = []
    async for ev in review_agent.reply_stream(UserMsg(name="user", content="给张伟提额到5万")):
        if isinstance(ev, RequireUserConfirmEvent):
            emitted_confirm_events.append(ev.tool_calls[0].name)

    # ------------------------------------------------------------------
    # 实验 2A-3：内置 `ReplyBudgetControlMiddleware` 在连续工具调用超预算时自动注入收敛提示并锁定 `tool_choice="none"`
    # ------------------------------------------------------------------
    budget_model = ReplayableReActChatModel(
        scripted_steps=[
            PlannedStep(
                tool_calls=[
                    ToolCallSpec(
                        name="query_employee_spend_summary",
                        arguments={"cornum": "CORP8801", "employee_id": "EMP_ZHANG"},
                    )
                ]
            ),
            # 第二步原本还想继续调工具，但因首轮 Token 消耗已超过 token_budget=50，中间件强制传入 tool_choice="none"
            PlannedStep(
                text="预算受限自动收敛：张伟当月已用额度 ¥18,500，无逾期。",
                tool_calls=[
                    ToolCallSpec(name="detect_abnormal_transactions", arguments={"cornum": "CORP8801"})
                ],
            ),
        ],
        stream=False,
    )
    budget_agent = Agent(
        name="l2_budget_agent",
        system_prompt="你是成本敏感型查询助手。",
        model=budget_model,
        toolkit=Toolkit(tools=build_billing_tools()),
        middlewares=[ReplyBudgetControlMiddleware(token_budget=50)],
        react_config=ReActConfig(max_iters=4),
        injection_config=InjectionConfig(inject_runtime_state=False),
    )
    budget_reply = await budget_agent.reply(UserMsg(name="user", content="详查张伟账单"))

    # ------------------------------------------------------------------
    # 实验 2B：复现中间件洋葱顺序颠倒导致的误伤陷阱 + 记录完整 7 钩子洋葱轨迹
    # ------------------------------------------------------------------
    draft_with_think_noise = (
        "<think>提醒自己：绝不能写按常规逻辑推测，也不要泄露见第3.2节！</think>"
        "企业管理员可在【卡片管理】->【额度管理】发起临时调额，提交后须经企业授权复核员审批通过方可实时生效。"
    )

    # 错误顺序：[ThinkStrip(外), Precheck(内)] -> Precheck 先看到未剥离 <think> 的原始 Msg，触发误判！
    wrong_agent = Agent(
        name="wrong_order_agent",
        system_prompt="客服助手",
        model=ReplayableReActChatModel(scripted_steps=[PlannedStep(text=draft_with_think_noise)], stream=True),
        middlewares=[
            ThinkTagCleanMiddleware(),
            BufferedDraftPrecheckMiddleware(user_raw_query="临时额度怎么调", target_object="临时额度"),
        ],
        injection_config=InjectionConfig(inject_runtime_state=False),
    )
    wrong_msg = await wrong_agent.reply(UserMsg(name="u", content="临时额度怎么调"))

    # 正确顺序：[Precheck(外), ThinkStrip(内)] -> 内层 ThinkStrip 在 yield Msg 前已剥净 <think>，外层 Precheck 零误报！
    # 注：对于流式增量 TextBlockDeltaEvent，需在完稿 Msg 层对齐清洁文本
    right_agent = Agent(
        name="right_order_agent",
        system_prompt="客服助手",
        model=ReplayableReActChatModel(scripted_steps=[PlannedStep(text=draft_with_think_noise)], stream=True),
        middlewares=[
            BufferedDraftPrecheckMiddleware(user_raw_query="临时额度怎么调", target_object="临时额度"),
            ThinkTagCleanMiddleware(),
        ],
        injection_config=InjectionConfig(inject_runtime_state=False),
    )
    right_msg = await right_agent.reply(UserMsg(name="u", content="临时额度怎么调"))

    # 采集双层探针的精确洋葱进出序
    onion_trace: list[str] = []
    probe_agent = Agent(
        name="onion_probe_agent",
        system_prompt="基础提示词",
        model=ReplayableReActChatModel(
            scripted_steps=[
                PlannedStep(
                    tool_calls=[
                        ToolCallSpec(
                            name="query_employee_spend_summary",
                            arguments={"cornum": "CORP8801", "employee_id": "EMP_ZHANG"},
                        )
                    ]
                ),
                PlannedStep(text="查询完毕"),
            ],
            stream=False,
        ),
        toolkit=Toolkit(tools=build_billing_tools()),
        middlewares=[
            OnionTraceProbeMiddleware("MW_Outer", onion_trace),
            OnionTraceProbeMiddleware("MW_Inner", onion_trace),
        ],
        injection_config=InjectionConfig(inject_runtime_state=False),
    )
    await probe_agent.reply(UserMsg(name="u", content="查账单"))

    return {
        "layer": "L2_Middleware_Aspect_Composition",
        "acgs_hard_deny": {
            "attack_sql": "DROP TABLE t_card_ledger; --",
            "final_reply": blocked_msg.get_text_content(),
            "think_tag_stripped": "<think>" not in blocked_msg.get_text_content(),
            "elapsed_ms_recorded": "elapsed_ms" in blocked_msg.metadata,
        },
        "acgs_zero_intrusion_hitl_escalation": {
            "underlying_tool_default_permission": "ALLOW",
            "escalated_confirm_events": emitted_confirm_events,
        },
        "budget_control_wrapup": {
            "call_1_tool_choice": budget_model.call_traces[0].tool_choice,
            "call_2_forced_tool_choice": budget_model.call_traces[1].tool_choice,
            "final_reply": budget_reply.get_text_content(),
        },
        "pitfall_middleware_ordering": {
            "wrong_order_precheck_violations": wrong_msg.metadata.get("precheck_violations", []),
            "right_order_precheck_violations": right_msg.metadata.get("precheck_violations", []),
            "onion_execution_trace": onion_trace,
        },
    }
