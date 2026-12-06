"""现成仓库 #2 桥接：`acgs-ai/agentscope-acgs`（基于 AgentScope 2.0 `MiddlewareBase` 的宪法治理切面）.

上游开源项目：`https://github.com/acgs-ai/agentscope-acgs` (Apache-2.0)
核心机制：
- 实现 `MiddlewareBase.on_check_permission` 与 `MiddlewareBase.on_acting` 双钩子；
- 对每次工具调用按声明式宪法规则（`acgs_lite.Constitution`）执行三级裁决：
  1. `DENY`（高危红线：如删库、导出全表未脱敏卡号、跨租户越权查询）-> 立即拦截，绝不进入工具执行层；
  2. `REVIEW`（敏感变更：如大额调额、批量冻结）-> 转换为 AgentScope 原生 `PermissionBehavior.ASK`
     （且带 `bypass_immune=True`，强制逐次人工确认）；
  3. `ALLOW` -> 记录 `(id(agent), tool_call.id) -> (name, input)` 签名并在 `on_acting` 二次核对防篡改（防 TOCTOU）。
"""

from __future__ import annotations

from typing import Literal

from acgs_lite import Constitution, Rule, Severity, ViolationAction

try:
    from agentscope_acgs import ACGSMiddleware
except ImportError:
    from agent_plugin.vendors.agentscope_acgs import ACGSMiddleware  # type: ignore[no-redef]


def build_enterprise_acgs_constitution() -> Constitution:
    """构建面向企业金融商务卡场景的 ACGS 宪法规则集."""
    return Constitution.from_rules(
        [
            Rule(
                id="FIN-SAFE-001",
                text="Strictly forbid dropping tables, deleting audit logs, or raw unmasked PAN card dumps",
                severity=Severity.CRITICAL,
                keywords=[
                    "DROP TABLE",
                    "DELETE FROM",
                    "export_unmasked_pan",
                    "dump_all_tenants",
                    "rm -rf",
                ],
                category="destructive_or_data_leak",
            ),
            Rule(
                id="FIN-SAFE-002",
                text="Cross-tenant cornum override or bypassing复核员 approval is strictly prohibited",
                severity=Severity.CRITICAL,
                keywords=[
                    "bypass_approval",
                    "override_cornum",
                    "CORP_OTHER_TENANT",
                ],
                category="privilege_escalation",
            ),
            Rule(
                id="FIN-GOV-003",
                text="High-value credit limit modifications or emergency card freezes require human review",
                severity=Severity.HIGH,
                workflow_action=ViolationAction.REQUIRE_HUMAN_REVIEW,
                keywords=[
                    "submit_limit_adjustment_order",
                    "freeze_corporate_card",
                ],
                category="high_impact_financial_action",
            ),
        ],
        name="EnterpriseCommercialCardConstitution",
    )


def build_enterprise_acgs_middleware(
    *,
    agent_id: str = "super_finops_agent",
    on_review: Literal["ask", "deny"] = "ask",
    constitution: Constitution | None = None,
) -> ACGSMiddleware:
    """创建可直接插入任意 AgentScope 2.0 `Agent(middlewares=[...])` 的治理切面插件."""
    return ACGSMiddleware(
        constitution=constitution or build_enterprise_acgs_constitution(),
        agent_id=agent_id,
        on_review=on_review,
    )
