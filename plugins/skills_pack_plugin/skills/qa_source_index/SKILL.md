---
name: qa_source_index
description: 当需要从多源知识库（标准问答库、用户操作手册、历史审计档案）定位权威出处并防止无据脑补时使用本技能。
metadata:
  upstream_repo: "https://github.com/agentscope-ai/skills (skills/QA_source_index-zh)"
  version: "1.1-adapted"
---

# 多源知识检索与证据对齐规范 (QA Source Index)

> 源自开源仓库 `agentscope-ai/skills` (`QA_source_index-zh`)。

## 检索与引证纪律
1. **双路交叉印证**：优先检索经业务审核的「标准问答库（`search_standard_qa`）」，再用「用户操作手册（`search_user_manual`）」补齐期限与状态限制。
2. **禁止表面词漂移**：用户询问“员工的临时额度”时，核心对象为“临时额度”而非“员工编号管理”。
3. **75字紧邻披露**：凡提及“实时生效”，必须在同一句或紧邻上下文明确写出“须经企业授权复核员审批通过”。
