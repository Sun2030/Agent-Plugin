# Agent-Plugin — 基于 AgentScope 2.0 的多层次智能体合并与插件化微内核实践

> **实验分支导读** · [按需能力与跨框架接入实录](docs/declarative_capability_runtime.md)记录了本分支的接口、兼容变化、验证结果与限制。起点与选型依据见[六组实验重写稿](docs/agentscope2_multi_layer_composition_and_plugin_architecture_gpt_rewritten.md)。下方为原实验背景。
>
> 最小实验在 Python 3.12 环境安装 `uv pip install -e '.[dev,foreign]' 'agentscope==2.0.12'` 后执行 `python experiments/run_capability_runtime.py`。完整回归另需同级 ESPAgent 及其依赖。

本仓库是围绕 **AgentScope 2.0 (`v2.0.12`)** 智能体合并（Merging）与插件化组合（Plugin-based Composition）开展的全栈实证探索工程。

我们在**不修改现成仓库一行源码**的前提下，将多个真实开源/业务仓库与三类典型自研专职 Agent 进行了从 **功能原子层（L1）** 到 **声明式插件微内核层（L6）** 的六层递进融合实验，并产出了可一键复现的测试套件、量化证据与深度技术分享文章。

---

## 一、参与合并与对标的真实代码仓库矩阵

| 来源类型 | 仓库 / 模块 | 代表的典型角色 | 在本工程中的融合方式 |
| :--- | :--- | :--- | :--- |
| **内部现成仓库** | `Sun2030/ESPAgent` | 政策制度双路 RAG 客服应用（含工具、中间件、编排器、FastAPI+SSE） | 零侵入桥接于 [`esp_repo_bridge.py`](src/agent_plugin/integrations/esp_repo_bridge.py) 与 [`esp_knowledge_plugin`](plugins/esp_knowledge_plugin/) |
| **外部开源仓库** | `acgs-ai/agentscope-acgs` | 基于 `MiddlewareBase` 的宪法级工具调用权限治理与审计插件 | 桥接于 [`acgs_repo_bridge.py`](src/agent_plugin/integrations/acgs_repo_bridge.py) 与 [`acgs_governance_plugin`](plugins/acgs_governance_plugin/) |
| **外部开源仓库** | `agentscope-ai/skills` | 官方 `SKILL.md` 声明式技能包（`make_plan`、`QA_source_index`） | 封装于 [`skills_pack_plugin`](plugins/skills_pack_plugin/) 经 `LocalSkillLoader` 按需加载 |
| **外部架构参考** | `agentscope-ai/QwenPaw` | 38.5k★ 旗舰个人助手的 `PluginManifest` + `TeardownLedger` 插件体系 | 提炼升维为 [`src/agent_plugin/microkernel/`](src/agent_plugin/microkernel/) 微内核底座 |
| **自研典型原型** | `billing_analyst` / `risk_auditor` / `workorder_executor` + Stdio MCP Server | 补齐「结构化账单洞察」、「风控规则测算/独立复核」与「带 HITL 人工确认的写操作工单」三大典型象限 | 实现于 [`src/agent_plugin/agents/`](src/agent_plugin/agents/) 与 [`finops_billing_mcp_server.py`](mcp_servers/finops_billing_mcp_server.py) |

---

## 二、仓库目录结构

```text
Agent-Plugin/
├── pyproject.toml                         # 工程依赖配置（agentscope>=2.0.12, fastapi, mcp>=2.0, a2a-sdk, acgs-lite）
├── plugins/                               # 【L6 标准声明式插件包】每个插件均含 plugin.json 清单与受控入口
│   ├── acgs_governance_plugin/            # 宪法级安全切面插件（priority=10 最外层门禁）
│   ├── esp_knowledge_plugin/              # ESPAgent 双路知识工具组、净水中间件与政策专家插件
│   ├── skills_pack_plugin/                # 多源 SKILL.md 渐进式技能包插件
│   ├── finops_analytics_plugin/           # 企业账单分析与风控试算插件（依赖 esp_knowledge_plugin）
│   └── workorder_hitl_plugin/             # 调额工单 HITL 写操作插件（依赖 acgs 与 finops 双插件）
├── mcp_servers/
│   └── finops_billing_mcp_server.py       # 独立子进程 Stdio MCP Server（JSON-RPC over stdio）
├── src/agent_plugin/
│   ├── models/                            # 继承真实 ChatModelBase 的可观测确定性 ReAct 模型 & OpenAI 网关切换器
│   ├── integrations/                      # 现成仓库 ESPAgent 与 agentscope-acgs 零侵入桥接层
│   ├── agents/                            # 三类互补典型功能 Agent（数据洞察 / 风控审计 / 事务工单 HITL）
│   ├── layers/                            # L1 ~ L6 六大合并层次独立实验与踩坑复现模块
│   ├── microkernel/                       # 平台级插件微内核（PluginManifest / PluginContext / TeardownLedger / AgentPluginHost）
│   └── vendors/agentscope_acgs/           # 附带完整 Apache-2.0 许可证归属的三方治理中间件内嵌副本
├── experiments/
│   └── run_all_explorations.py            # 一键全量实证运行器（输出量化证据 JSON）
├── tests/
│   └── test_all_layers_and_microkernel.py # 全覆盖自动化验收测试套件（7 大异步端到端测试组）
└── docs/
    ├── evidence/exploration_evidence.json # 真实 AgentScope 2.0.12 运行生成的实测证据快照
    └── agentscope2_multi_layer_composition_and_plugin_architecture.md  # 【核心产出】深度技术分享文章
```

---

## 三、快速运行与复现验证

```bash
# 1. 一键运行 L1 ~ L6 全部层次实验并刷新量化证据 JSON
OTEL_INSTRUMENTATION_A2A_SDK_ENABLED=false python3 experiments/run_all_explorations.py

# 2. 运行全套自动化验收测试
OTEL_INSTRUMENTATION_A2A_SDK_ENABLED=false python3 -m unittest discover -s tests -v
```

> 详细原理推导、架构图解、踩坑排障实录与选型决策矩阵，请直接阅读技术分享长文：
> **[`docs/agentscope2_multi_layer_composition_and_plugin_architecture.md`](docs/agentscope2_multi_layer_composition_and_plugin_architecture.md)**
