---
name: make_plan
description: 当面临跨知识库、账单数据与工单操作的多步复合任务时使用本技能，先生成有依赖顺序和检查点的执行计划，再逐步调用对应工具组或子智能体。
metadata:
  upstream_repo: "https://github.com/agentscope-ai/skills (skills/make_plan-zh)"
  version: "1.3-adapted"
---

# 制定多步协同执行计划 (Make Plan)

> 源自开源仓库 `agentscope-ai/skills` (`make_plan-zh`) 并适配企业多域协同规范。

## 核心准则
1. **先规约后执行**：遇到同时涉及「制度查询 + 实时账单核对 + 风险敞口试算 + 工单提报」的复合请求，禁止跳步直接调用写操作工具。
2. **显式标注前置依赖**：
   - 阶段一：激活 `esp_knowledge` 工具组或委派 `esp_policy_expert` 获取权威制度与审批前提；
   - 阶段二：激活 `finops_billing` 工具组或委派 `billing_analyst` / `risk_auditor` 校验企业可用授信池与逾期红线；
   - 阶段三：仅当 `risk_passed=true` 时，才允许进入 `workorder_ops` 发起工单并等待人工确认（HITL）。
3. **结论溯源**：最终答复必须同时保留制度条目号（如 `STD-QA-TEMP-LIMIT-001`）与复核员审批前提。
