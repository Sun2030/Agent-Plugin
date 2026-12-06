#!/usr/bin/env python3
"""独立进程企业账单与授信敞口 MCP Server（基于官方 `mcp>=2.0` Stdio 传输协议）.

用于验证 AgentScope 2.0 在 L1（`Toolkit(mcps=[...])`）与 L5（跨进程工具协议联邦）层次下，
如何通过 `MCPClient(is_stateful=True, mcp_config=StdioMCPConfig(...))` 零耦合挂载外部微服务能力。
"""

from __future__ import annotations

import json
from typing import Any

from mcp.server import MCPServer

server = MCPServer(
    name="finops_billing_mcp",
    version="1.0.0",
    instructions="提供企业商务卡实时账单汇总、持卡人消费流水与企业授信敞口试算只读服务。",
)

_CORP_LEDGER_DB: dict[str, dict[str, Any]] = {
    "CORP8801": {
        "corp_name": "星海智造科技有限公司",
        "total_credit_line": 500000,
        "used_credit_exposure": 310000,
        "available_credit_pool": 190000,
        "employees": {
            "EMP_ZHANG": {
                "holder_name": "张伟",
                "card_tail": "6228",
                "fixed_limit": 20000,
                "current_month_spend": 18500,
                "overdue_amount": 0,
                "card_status": "NORMAL",
                "recent_categories": ["差旅机票", "酒店住宿", "高铁客运"],
            },
            "EMP_LI": {
                "holder_name": "李娜",
                "card_tail": "9014",
                "fixed_limit": 15000,
                "current_month_spend": 14900,
                "overdue_amount": 1200,
                "card_status": "OVERDUE_LOCK",
                "recent_categories": ["商务宴请", "办公采购"],
            },
        },
    }
}


@server.tool(
    name="mcp_query_corp_card_ledger",
    description="按企业号(cornum)与员工编号查询商务卡实时账单消费、固定额度与逾期状态。",
)
def mcp_query_corp_card_ledger(cornum: str, employee_id: str = "EMP_ZHANG") -> str:
    corp = _CORP_LEDGER_DB.get(cornum)
    if corp is None:
        return json.dumps({"status": "NOT_FOUND", "cornum": cornum}, ensure_ascii=False)
    emp = corp["employees"].get(employee_id)
    return json.dumps(
        {
            "status": "OK",
            "cornum": cornum,
            "corp_name": corp["corp_name"],
            "available_credit_pool": corp["available_credit_pool"],
            "employee_ledger": emp,
        },
        ensure_ascii=False,
    )


@server.tool(
    name="mcp_simulate_temp_limit_quota",
    description="根据企业剩余授信敞口与员工逾期/卡片状态，试算目标临时额度是否满足风控硬约束。",
)
def mcp_simulate_temp_limit_quota(
    cornum: str,
    employee_id: str,
    requested_temp_limit: int,
    valid_days: int = 30,
) -> str:
    corp = _CORP_LEDGER_DB.get(cornum)
    if corp is None or employee_id not in corp["employees"]:
        return json.dumps({"eligible": False, "reason": "企业或员工档案不存在"}, ensure_ascii=False)
    emp = corp["employees"][employee_id]
    delta_needed = max(0, requested_temp_limit - int(emp["fixed_limit"]))
    reasons: list[str] = []
    if emp["overdue_amount"] > 0 or emp["card_status"] != "NORMAL":
        reasons.append(f"员工当前状态为 {emp['card_status']} 且逾期金额 {emp['overdue_amount']} 元，禁止提额")
    if valid_days > 90:
        reasons.append(f"申请有效期 {valid_days} 天超过手册规定的 90 天上限")
    if delta_needed > corp["available_credit_pool"]:
        reasons.append(
            f"新增敞口 {delta_needed} 元超过企业剩余可用授信池 {corp['available_credit_pool']} 元"
        )
    return json.dumps(
        {
            "eligible": len(reasons) == 0,
            "cornum": cornum,
            "employee_id": employee_id,
            "fixed_limit": emp["fixed_limit"],
            "requested_temp_limit": requested_temp_limit,
            "delta_exposure": delta_needed,
            "corp_available_pool_after": corp["available_credit_pool"] - delta_needed,
            "requires_reviewer_approval": True,
            "rejection_reasons": reasons,
        },
        ensure_ascii=False,
    )


if __name__ == "__main__":
    server.run(transport="stdio")
