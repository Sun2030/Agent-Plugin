"""典型功能智能体 #2：【风控规则测算与合规审计型 Agent】(`risk_auditor`).

代表象限：规则引擎计算、授信敞口压力测试、以及作为 `GoalPipeline` / `SOPEngine` 中的独立复核官（Verifier）。
"""

from __future__ import annotations

import json
from typing import Annotated, Any

from agentscope.agent import Agent, InjectionConfig, ReActConfig
from agentscope.middleware import MiddlewareBase
from agentscope.model import ChatModelBase
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import FunctionTool, ToolBase, Toolkit
from pydantic import Field

from agent_plugin.models.deterministic_react_model import (
    PlannedStep,
    ReplayableReActChatModel,
    ToolCallSpec,
    collect_tool_results,
    extract_all_text,
)

_ALLOW_READONLY = PermissionDecision(
    behavior=PermissionBehavior.ALLOW,
    message="只读风控试算工具自动放行",
)


def build_risk_tools(*, include_generic_collision_tool: bool = False) -> list[ToolBase]:
    """构建风控准入与额度试算工具集."""

    async def evaluate_temp_limit_risk(
        fixed_limit: Annotated[int, Field(description="当前固定额度（元）")],
        requested_limit: Annotated[int, Field(description="申请调整后的目标临时额度（元）")],
        corp_available_pool: Annotated[int, Field(description="企业当前剩余可用授信池（元）")],
        overdue_amount: Annotated[int, Field(description="持卡人当前逾期金额（元）")] = 0,
        valid_days: Annotated[int, Field(description="申请临时额度有效天数")] = 30,
    ) -> str:
        """执行商务卡临时提额四维硬风控准入校验（逾期零容忍 + 90天期限上限 + 敞口覆盖率 + 复核员审批等级）。"""
        delta = max(0, requested_limit - fixed_limit)
        violations: list[str] = []
        if overdue_amount > 0:
            violations.append(f"持卡人存在逾期未还金额 ¥{overdue_amount}，触发一票否决")
        if valid_days > 90:
            violations.append(f"有效期 {valid_days} 天超出企服手册 90 天硬上限")
        if delta > corp_available_pool:
            violations.append(f"新增授信占用 ¥{delta} 超出企业剩余授信池 ¥{corp_available_pool}")

        approval_tier = "DUAL_EXEC_REVIEW" if requested_limit >= 50000 else "STANDARD_REVIEWER"
        return json.dumps(
            {
                "risk_passed": len(violations) == 0,
                "delta_exposure": delta,
                "pool_utilization_after": round(delta / max(1, corp_available_pool), 4),
                "approval_tier": approval_tier,
                "mandatory_clause": "提交后须经企业授权复核员审批通过方可实时生效",
                "violations": violations,
            },
            ensure_ascii=False,
        )

    tools: list[ToolBase] = [
        FunctionTool(
            evaluate_temp_limit_risk,
            name="evaluate_temp_limit_risk",
            is_concurrency_safe=True,
            is_read_only=True,
            permission=_ALLOW_READONLY,
        )
    ]

    if include_generic_collision_tool:
        async def query_records(key: Annotated[str, Field(description="风控黑名单主键")]) -> str:
            """查询风控拦截记录（用于复现跨模块同名工具覆盖问题）。"""
            return json.dumps({"source": "risk_domain", "key": key, "risk_hits": 0}, ensure_ascii=False)

        tools.append(
            FunctionTool(
                query_records,
                name="query_records",
                is_concurrency_safe=True,
                is_read_only=True,
                permission=_ALLOW_READONLY,
            )
        )

    return tools


def _default_risk_model() -> ChatModelBase:
    def _planner(messages: list[Any], tools: list[dict] | None, tool_choice: Any, idx: int) -> PlannedStep:
        tool_results = collect_tool_results(messages)
        available = {
            t["function"]["name"]
            for t in (tools or [])
            if isinstance(t, dict) and "function" in t
        }
        if "GenerateStructuredOutput" in available and tool_results:
            return PlannedStep(
                tool_calls=[
                    ToolCallSpec(
                        name="GenerateStructuredOutput",
                        arguments={
                            "handover": (
                                "【风控审计结论】目标临额 ¥50,000（新增敞口 ¥30,000 <= 企业可用池 ¥190,000，"
                                "有效期 30 天 <= 90 天上限，逾期 ¥0），风控准入通过（risk_passed=true）；"
                                "审批等级 DUAL_EXEC_REVIEW，提交后须经企业授权复核员审批通过方可实时生效。"
                            )
                        },
                    )
                ]
            )

        if not tool_results and "evaluate_temp_limit_risk" in available:
            return PlannedStep(
                thinking="调用四维硬风控引擎测算固定额度2万提至5万的授信敞口与期限合规性。",
                tool_calls=[
                    ToolCallSpec(
                        name="evaluate_temp_limit_risk",
                        arguments={
                            "fixed_limit": 20000,
                            "requested_limit": 50000,
                            "corp_available_pool": 190000,
                            "overdue_amount": 0,
                            "valid_days": 30,
                        },
                    )
                ],
            )

        return PlannedStep(
            text=(
                "风控准入测算通过（`risk_passed=true`）：新增授信敞口 ¥30,000（占企业剩余授信池 15.79%），"
                "30 天期限符合 <=90 天规范；触发审批等级 `DUAL_EXEC_REVIEW`，"
                "注意：提交后须经企业授权复核员审批通过方可实时生效。"
            )
        )

    return ReplayableReActChatModel(model_name="finops-risk-qwen3", planner=_planner, stream=True)


def build_risk_evaluator_agent(
    *,
    model: ChatModelBase | None = None,
    middlewares: list[MiddlewareBase] | None = None,
    name: str = "risk_auditor",
) -> Agent:
    """组装专职「风控规则试算与合规审计」Agent."""
    return Agent(
        middlewares=middlewares,
        name=name,
        system_prompt=(
            "你是企业金融风控合规审计官（risk_auditor），严格校验授信敞口、逾期红线、90天期限与复核员审批前提。"
        ),
        model=model or _default_risk_model(),
        toolkit=Toolkit(tools=build_risk_tools()),
        react_config=ReActConfig(max_iters=4),
        injection_config=InjectionConfig(inject_runtime_state=False),
    )


def build_sop_or_goal_verifier_agent(*, middlewares: list[MiddlewareBase] | None = None, name: str = "compliance_verifier") -> Agent:
    """构建专用于 `GoalPipeline` 与 `SOPStep` 的独立合规复核 Agent.

    核查标准：
    - 若执行报告遗漏「复核员审批通过方可实时生效」或遗漏「90天有效期/敞口核验」关键要素，首次打回（fail）并给出精确修复指令；
    - 当补齐全部风控与政策前提后裁定通过（pass）。
    """

    def _verifier_planner(messages: list[Any], tools: list[dict] | None, tool_choice: Any, idx: int) -> PlannedStep:
        text = extract_all_text(messages)
        schema_props: set[str] = set()
        for t in tools or []:
            fn = t.get("function", {})
            if fn.get("name") == "GenerateStructuredOutput":
                schema_props = set(fn.get("parameters", {}).get("properties", {}).keys())

        has_approval_clause = "复核员" in text and "实时生效" in text
        has_quota_fact = ("190,000" in text or "190000" in text or "30,000" in text or "STD-QA" in text)

        # GoalPipeline 使用 `{"result": "pass"|"fail"|"impossible", "message": "..."}`
        if "result" in schema_props:
            if has_approval_clause and has_quota_fact:
                return PlannedStep(
                    tool_calls=[
                        ToolCallSpec(
                            name="GenerateStructuredOutput",
                            arguments={
                                "result": "pass",
                                "message": "答复已同时包含企业授信池实测数据、90天规则及复核员审批实时生效前提，核验通过。",
                            },
                        )
                    ]
                )
            return PlannedStep(
                tool_calls=[
                    ToolCallSpec(
                        name="GenerateStructuredOutput",
                        arguments={
                            "result": "fail",
                            "message": (
                                "合规打回：答复草稿遗漏了核心风控前提！"
                                "请补充：1) 须经企业授权复核员审批通过方可实时生效；2) 企业剩余可用授信池 ¥190,000 对账依据。"
                            ),
                        },
                    )
                ]
            )

        # SOPStep 使用 `{"passed": bool, "message": "..."}`
        passed = has_approval_clause or has_quota_fact or "ORD-" in text
        return PlannedStep(
            tool_calls=[
                ToolCallSpec(
                    name="GenerateStructuredOutput",
                    arguments={
                        "passed": passed,
                        "message": "" if passed else "交接物缺少明确的政策编号、敞口金额或工单凭证号，请补齐后重交。",
                    },
                )
            ]
        )

    return Agent(
        middlewares=middlewares,
        name=name,
        system_prompt="你是独立合规终审官，严格审查执行智能体提交的报告是否具备完整依据与审批前提。",
        model=ReplayableReActChatModel(model_name="verifier-qwen3", planner=_verifier_planner, stream=False),
        react_config=ReActConfig(max_iters=2),
        injection_config=InjectionConfig(inject_runtime_state=False),
    )
