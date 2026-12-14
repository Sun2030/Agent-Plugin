"""典型功能智能体 #1：【数据洞察与账单分析型 Agent】(`billing_analyst`).

代表象限：只读结构化数据查询、指标聚合计算与异常消费归因（ChatBI / Data Agent 原型）。
同时刻意提供一个通用工具名 `query_records` 的可选变体，用于在 L1/L6 实验复现多仓库合并时的「同名工具静默覆盖陷阱」。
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
    message="只读企业账单分析工具自动放行",
)

_BILLING_DATA: dict[str, dict[str, Any]] = {
    "CORP8801": {
        "corp_name": "星海智造科技有限公司",
        "billing_cycle": "2026-12",
        "total_credit_line": 500000,
        "used_exposure": 310000,
        "available_pool": 190000,
        "cards": {
            "EMP_ZHANG": {
                "holder": "张伟",
                "card_tail": "6228",
                "fixed_limit": 20000,
                "mtd_spend": 18500,
                "utilization_rate": "92.5%",
                "overdue_amount": 0,
                "top_merchants": ["中国国航 ¥9,800", "华住酒店集团 ¥6,200", "铁路12306 ¥2,500"],
            },
            "EMP_LI": {
                "holder": "李娜",
                "card_tail": "9014",
                "fixed_limit": 15000,
                "mtd_spend": 14900,
                "utilization_rate": "99.3%",
                "overdue_amount": 1200,
                "top_merchants": ["高端餐饮 ¥11,400", "数码商城 ¥3,500"],
            },
        },
    }
}


def build_billing_tools(*, include_generic_collision_tool: bool = False) -> list[ToolBase]:
    """构建企业账单分析工具集."""

    async def query_employee_spend_summary(
        cornum: Annotated[str, Field(description="企业客户号，如 CORP8801")] = "CORP8801",
        employee_id: Annotated[str, Field(description="员工编号，如 EMP_ZHANG 或 EMP_LI")] = "EMP_ZHANG",
    ) -> str:
        """查询指定企业员工当月商务卡账单消费汇总、额度使用率及高频商户分布。"""
        corp = _BILLING_DATA.get(cornum)
        if not corp or employee_id not in corp["cards"]:
            return json.dumps({"found": False, "cornum": cornum, "employee_id": employee_id}, ensure_ascii=False)
        return json.dumps(
            {
                "found": True,
                "cornum": cornum,
                "corp_name": corp["corp_name"],
                "billing_cycle": corp["billing_cycle"],
                "corp_available_pool": corp["available_pool"],
                "card_summary": corp["cards"][employee_id],
            },
            ensure_ascii=False,
        )

    async def detect_abnormal_transactions(
        cornum: Annotated[str, Field(description="企业客户号")] = "CORP8801",
    ) -> str:
        """扫描企业当月是否存在超授信警戒线或逾期锁卡的异常商务卡账户。"""
        corp = _BILLING_DATA.get(cornum, {})
        alerts = []
        for eid, info in corp.get("cards", {}).items():
            if info["overdue_amount"] > 0:
                alerts.append(f"{eid}({info['holder']}): 存在逾期欠款 ¥{info['overdue_amount']}")
            elif info["mtd_spend"] / info["fixed_limit"] >= 0.9:
                alerts.append(f"{eid}({info['holder']}): 当月额度使用率高达 {info['utilization_rate']}，差旅刚需接近触顶")
        return json.dumps({"cornum": cornum, "alerts": alerts}, ensure_ascii=False)

    tools: list[ToolBase] = [
        FunctionTool(
            query_employee_spend_summary,
            name="query_employee_spend_summary",
            is_concurrency_safe=True,
            is_read_only=True,
            permission=_ALLOW_READONLY,
        ),
        FunctionTool(
            detect_abnormal_transactions,
            name="detect_abnormal_transactions",
            is_concurrency_safe=True,
            is_read_only=True,
            permission=_ALLOW_READONLY,
        ),
    ]

    if include_generic_collision_tool:
        async def query_records(key: Annotated[str, Field(description="查询主键")]) -> str:
            """查询账单流水记录（用于演示多仓库通用工具名冲突）。"""
            return json.dumps({"source": "billing_domain", "key": key, "rows": 12}, ensure_ascii=False)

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


def _default_billing_model() -> ChatModelBase:
    def _planner(messages: list[Any], tools: list[dict] | None, tool_choice: Any, idx: int) -> PlannedStep:
        tool_results = collect_tool_results(messages)
        text = extract_all_text(messages)
        available = {
            t["function"]["name"]
            for t in (tools or [])
            if isinstance(t, dict) and "function" in t
        }
        emp = "EMP_LI" if ("李娜" in text or "EMP_LI" in text) else "EMP_ZHANG"

        if "GenerateStructuredOutput" in available and tool_results:
            return PlannedStep(
                tool_calls=[
                    ToolCallSpec(
                        name="GenerateStructuredOutput",
                        arguments={
                            "handover": (
                                f"【账单洞察结果】企业 CORP8801 剩余可用授信池 ¥190,000；"
                                f"目标员工 {emp} 固定额度 ¥20,000，当月差旅已消费 ¥18,500（使用率 92.5%），"
                                f"逾期金额 ¥0，账户状态正常，具备申请临时提额至 ¥50,000 的账务基础。"
                            )
                        },
                    )
                ]
            )

        if not tool_results and "query_employee_spend_summary" in available:
            return PlannedStep(
                thinking=f"正在调取 CORP8801 员工 {emp} 的实时账单与企业授信池余额。",
                tool_calls=[
                    ToolCallSpec(
                        name="query_employee_spend_summary",
                        arguments={"cornum": "CORP8801", "employee_id": emp},
                    )
                ],
            )

        return PlannedStep(
            text=(
                f"已完成账单核查：企业 `CORP8801` 总授信剩余可用池为 ¥190,000；"
                f"员工 `{emp}`（张伟，尾号 6228）固定额度 ¥20,000，当月差旅机酒已用 ¥18,500（92.5%），"
                f"当前逾期金额 ¥0，无违规消费记录。"
            )
        )

    return ReplayableReActChatModel(model_name="finops-billing-qwen3", planner=_planner, stream=True)


def build_billing_analytics_agent(
    *,
    model: ChatModelBase | None = None,
    middlewares: list[MiddlewareBase] | None = None,
    name: str = "billing_analyst",
) -> Agent:
    """组装专职「企业账单与消费洞察」Agent."""
    return Agent(
        middlewares=middlewares,
        name=name,
        system_prompt=(
            "你是企业商务卡数据洞察专家（billing_analyst），负责核查持卡人账单流水、"
            "额度使用率、企业总授信剩余敞口及异常消费预警。所有数值结论必须源自工具查询结果。"
        ),
        model=model or _default_billing_model(),
        toolkit=Toolkit(tools=build_billing_tools()),
        react_config=ReActConfig(max_iters=4),
        injection_config=InjectionConfig(inject_runtime_state=False),
    )
