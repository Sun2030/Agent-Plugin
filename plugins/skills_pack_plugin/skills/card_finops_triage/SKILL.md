---
name: card_finops_triage
description: 企业商务卡「政策-账务-风控-工单」四合一联查排障标准作业规范，指导何时拒绝提额、何时触发人工复核。
metadata:
  source: "Agent-Plugin Enterprise SOP"
  version: "1.0"
---

# 企业商务卡账务与额度联查分诊指南 (Card FinOps Triage)

## 四步标准分诊表
| 检查维度 | 判定条件 | 处置动作 |
| :--- | :--- | :--- |
| 逾期红线 | `overdue_amount > 0` 或 `card_status != NORMAL` | 立即拒绝提额，提示先结清逾期欠款 |
| 期限上限 | `valid_days > 90` | 拒绝或提示将申请天数收敛至 90 天以内 |
| 企业授信池 | `requested_limit - fixed_limit > corp_available_pool` | 拒绝提额，提示联系客户经理扩充企业总授信 |
| 复核等级 | `requested_limit >= 50000` | 标记 `DUAL_EXEC_REVIEW`，触发 HITL 人工确认后提交工单 |
