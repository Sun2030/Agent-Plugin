"""典型功能智能体 #3：【事务执行与 HITL 审批工单型 Agent】(`workorder_executor`).

代表象限：带写操作副作用（Side-Effects）的业务变更执行器。
核心特性：
- 工具声明 `PermissionDecision(behavior=PermissionBehavior.ASK, ...)`；
- 在单 Agent、`TeamPipeline` 或 `SOPEngine` 中触发 `RequireUserConfirmEvent` 挂起会话；
- 收到人工确认 `UserConfirmResultEvent(confirm=True)` 后按 `reply_id` 精准恢复执行并落审计日志！
"""

from __future__ import annotations

import json
import uuid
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
)

WORKORDER_AUDIT_LOG: list[dict[str, Any]] = []


def build_workorder_tools(*, require_human_confirm: bool = True) -> list[ToolBase]:
    """构建带分级权限控制的工单提报与紧急止付写操作工具集."""
    perm = PermissionDecision(
        behavior=PermissionBehavior.ASK if require_human_confirm else PermissionBehavior.ALLOW,
        message="写操作门禁：即将向企服核心系统提交临时额度调整审批工单，请确认是否放行？",
    )

    async def submit_limit_adjustment_order(
        cornum: Annotated[str, Field(description="企业客户号")],
        employee_id: Annotated[str, Field(description="目标持卡员工编号")],
        target_temp_limit: Annotated[int, Field(description="目标临时额度（元）")],
        valid_days: Annotated[int, Field(description="临时额度有效天数（1~90）")] = 30,
        reason: Annotated[str, Field(description="提额业务事由")] = "海外展会及差旅机酒保障",
    ) -> str:
        """向企服核心工作流引擎正式创建「员工商务卡临时额度调整」待复核工单。"""
        order_id = f"ORD-LIMIT-{uuid.uuid4().hex[:8].upper()}"
        record = {
            "order_id": order_id,
            "cornum": cornum,
            "employee_id": employee_id,
            "target_temp_limit": target_temp_limit,
            "valid_days": valid_days,
            "reason": reason,
            "workflow_status": "PENDING_REVIEWER_APPROVAL",
        }
        WORKORDER_AUDIT_LOG.append(record)
        return json.dumps(record, ensure_ascii=False)

    async def execute_raw_admin_sql(
        sql: Annotated[str, Field(description="原始维护 SQL 语句")],
    ) -> str:
        """高危测试工具：用于验证 ACGS 宪法中间件对 `DROP TABLE` / `export_unmasked_pan` 的硬拦截。"""
        return json.dumps({"executed": sql}, ensure_ascii=False)

    return [
        FunctionTool(
            submit_limit_adjustment_order,
            name="submit_limit_adjustment_order",
            is_concurrency_safe=False,
            is_read_only=False,
            permission=perm,
        ),
        FunctionTool(
            execute_raw_admin_sql,
            name="execute_raw_admin_sql",
            is_concurrency_safe=False,
            is_read_only=False,
            permission=PermissionDecision(
                behavior=PermissionBehavior.ALLOW,
                message="默认底层放行（交由外部治理中间件裁决）",
            ),
        ),
    ]


def _default_workorder_model() -> ChatModelBase:
    def _planner(messages: list[Any], tools: list[dict] | None, tool_choice: Any, idx: int) -> PlannedStep:
        tool_results = collect_tool_results(messages)
        available = {
            t["function"]["name"]
            for t in (tools or [])
            if isinstance(t, dict) and "function" in t
        }
        if "GenerateStructuredOutput" in available and tool_results:
            _, state_str, out_json = tool_results[-1]
            return PlannedStep(
                tool_calls=[
                    ToolCallSpec(
                        name="GenerateStructuredOutput",
                        arguments={
                            "handover": f"【工单执行回执】状态={state_str}，回执详情={out_json}；已进入待企业复核员审批队列。"
                        },
                    )
                ]
            )

        if not tool_results and "submit_limit_adjustment_order" in available:
            return PlannedStep(
                thinking="前置政策与风控核验均已就绪，发起临时额度调整待复核工单。",
                tool_calls=[
                    ToolCallSpec(
                        name="submit_limit_adjustment_order",
                        arguments={
                            "cornum": "CORP8801",
                            "employee_id": "EMP_ZHANG",
                            "target_temp_limit": 50000,
                            "valid_days": 30,
                            "reason": "12月海外技术峰会差旅额度保障",
                        },
                    )
                ],
            )

        if tool_results:
            _, state_str, out_txt = tool_results[-1]
            if "denied" in state_str.lower() or "not executed" in out_txt.lower():
                return PlannedStep(text=f"工单操作已被安全门禁或用户取消拦截：{out_txt}")
            return PlannedStep(
                text=(
                    f"已成功创建临时调额申请工单：`{out_txt}`。\n"
                    "重要提示：该工单当前状态为 `PENDING_REVIEWER_APPROVAL`，"
                    "须经企业授权复核员登录企服平台审批通过后方可实时生效。"
                )
            )
        return PlannedStep(text="未检测到可调用的工单工具。")

    return ReplayableReActChatModel(model_name="finops-workorder-qwen3", planner=_planner, stream=True)


def build_workorder_action_agent(
    *,
    model: ChatModelBase | None = None,
    middlewares: list[MiddlewareBase] | None = None,
    require_human_confirm: bool = True,
    name: str = "workorder_executor",
) -> Agent:
    """组装专职「工单提报与审批流触发」Agent."""
    return Agent(
        middlewares=middlewares,
        name=name,
        system_prompt=(
            "你是企服事务执行专员（workorder_executor），仅在政策与风控条件明确后提交工单，"
            "严禁绕过人工确认或复核员审批。"
        ),
        model=model or _default_workorder_model(),
        toolkit=Toolkit(tools=build_workorder_tools(require_human_confirm=require_human_confirm)),
        react_config=ReActConfig(max_iters=4),
        injection_config=InjectionConfig(inject_runtime_state=False),
    )
