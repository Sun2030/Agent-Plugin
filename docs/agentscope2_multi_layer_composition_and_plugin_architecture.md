# 从“烟囱式智能体”到“可插拔数字员工底座”：基于 AgentScope 2.0 的六层智能体合并与微内核插件架构深度实践

> **摘要**：在企业级 AI Agent 落地进入深水区后，真正的工程挑战往往不再是“如何写出第一个 MVP 智能体”，而是当团队手里已经有了多个独立演进的垂直 Agent（如政策问答客服、实时账单分析、风控额度测算、工单审批执行、安全合规审计）时，**如何在不推倒重写、不制造“超级单体屎山”的前提下，把它们优雅地合并或插件化组合起来？**
>
> 本文基于 **AgentScope 2.0 (`v2.0.12`)** 最新内核源码，结合真实存量业务仓库 `Sun2030/ESPAgent`、外部开源治理仓库 `acgs-ai/agentscope-acgs`、官方技能库 `agentscope-ai/skills`、旗舰应用 `agentscope-ai/QwenPaw` 以及自研的典型领域智能体，系统性地推演并实测了从 **L1 功能原子层** 到 **L6 声明式热插拔微内核层** 的六大组合范式。文末附全套可复现实验数据、真实踩坑排障实录与架构选型决策树。

---

## 零、问题缘起：当第一个 MVP 上线之后，麻烦才刚刚开始

在此前的 **《AgentScope 2.0 MVP Setup》** 实践中，我们基于 AgentScope 2.0 + FastAPI + TDSQL 构建了商务卡企业服务平台智能客服一期项目（[`ESPAgent`](https://github.com/Sun2030/ESPAgent)）。一期专注于把“政策问答”做到极致可靠——双路检索标准问答与操作手册、服务端流式缓冲、规则预检拦截幻觉。

然而，一期刚稳定运行，企业客户在真实对话窗口里提出的问题立刻突破了单一问答的边界：

> **企业管理员提问**：“帮我查一下员工张伟这个月商务卡花了多少、有没有逾期？如果公司授信池够用，现在帮他把临时额度调到 5 万（30天），顺便告诉我后续怎么审批生效？”

面对这句看似普通的提问，如果按照传统“烟囱式开发”，后台往往散落着四个彼此孤立的代码仓库或团队模块：
1. **政策客服仓（`ESPAgent`）**：懂制度与手册，但严禁触碰后台真实账务库与写操作接口；
2. **数据洞察仓（ChatBI / Billing）**：能查实时消费账单与企业授信池，但不懂企服平台菜单规则；
3. **风控工单仓（Risk & WorkOrder）**：能跑准入公式、提报核心调额工单，但涉及写操作副作用，必须引入人工二次确认（HITL）；
4. **安全治理仓（Security / ACGS）**：信息安全团队要求所有 Agent 工具调用前必须过“防删库、防越权、防明文卡号导出”红线审查。

如果我们粗暴地把四个仓库的 Prompt 拼在一起、把几十个工具函数塞进同一个列表，立刻会遭遇四大工程灾难：
- **上下文与 Schema 爆炸**：几十个工具的 JSON Schema 每轮白白烧掉数千 Token，模型注意力被严重稀释，频繁调错工具；
- **命名冲突与状态串味**：两个团队都写了名为 `query_records` 的工具，合并后静默互相覆盖，查账单变成了查黑名单；
- **切面逻辑面条化**：`<think>` 清洗、敏感词预检、SQL 拦截硬编码在主循环里，顺序稍微颠倒就会互相误伤；
- **无法按需热插拔**：某个下游工单系统凌晨维护时，无法在不重启主服务的前提下单独摘除工单插件。

我们真正期望的终局形态，是一个对前端用户表现为**单一连贯交互窗口**、而在后端具备**多层次热插拔与安全隔离能力**的超级数字员工工作台：

```text
+-----------------------------------------------------------------------------------+
|  企业商务卡超级数字员工工作台 (SuperAgent Workspace)        [插件管理中心: 5 已启用] |
+---------------------------------------------------------+-------------------------+
| 👤 企业授权人 (CORP8801):                                | 🔌 已装载运行时插件面板    |
| 帮张伟核查本月账单，若符合风控条件请将临额调至5万(30天)，   |                         |
| 并告知如何审批生效。                                      | [✓] acgs_governance     |
|                                                         |     L2 宪法门禁 (Prio 10)|
| 🤖 超级助理 (渐进激活 + 多专职协同中...):                   | [✓] esp_knowledge       |
|  ├─ 📖 [L1 Skill] 按需加载《商务卡账务与额度联查分诊规范》   |     L1/L2/L3 企服知识库  |
|  ├─ 🔍 [L3 并行委派]                                     | [✓] skills_pack         |
|  │   ├─ esp_policy_expert -> 命中 STD-QA-TEMP-LIMIT-001 |     L1 官方与SOP技能包   |
|  │   ├─ billing_analyst   -> 已用 ¥18,500 / 池余 ¥19万   | [✓] finops_analytics    |
|  │   └─ risk_auditor      -> 逾期 ¥0, 30天<=90天 [通过]  |     L1/L3 账单与风控测算 |
|  └─ 🛡️ [L2 ACGS门禁 + L3 HITL人工确认挂起]                | [✓] workorder_hitl      |
|     +-------------------------------------------------+ |     L3/L4 高敏工单写操作 |
|     | ⚠️ 高敏写操作确认 (FIN-GOV-003)                   | |     [点击一键热卸载 ⏏]   |
|     | 即将调用: submit_limit_adjustment_order          | |                         |
|     | 参数: 员工=张伟, 目标临额=¥50,000, 期限=30天      | | 📊 实时遥测快照          |
|     |       [ 确认放行 (Approve) ]   [ 拒绝 (Deny) ]   | | 首轮Schema节省: 54.59%  |
|     +-------------------------------------------------+ | 主控上下文压缩: 75.00%  |
|                                                         |                         |
| ✅ [人工确认后自动续跑完成]                                |                         |
| 已创建工单 ORD-LIMIT-9CBE3C90（状态：待复核）。            |                         |
| 重要提醒：提交后须经企业授权复核员登录企服平台审批通过方可   |                         |
| 实时生效！                                               |                         |
+---------------------------------------------------------+-------------------------+
```
*图 0-1：融合后的超级数字员工交互原型图（前端极简统一，后端六层解耦插拔）*

要实现这一蓝图，首先必须看透 AgentScope 2.0 的底层架构哲学。

---

## 一、理论基石：为什么 AgentScope 2.0 天生适合多层次合并？

在早期的智能体框架（包括 AgentScope 0.x/1.x 早期版本或传统链式框架）中，不同能力的智能体往往通过**类继承（Subclassing）**来扩展——例如 `DialogAgent`、`ReActAgent`、`RAGAgent`、`SQLAgent`。**类继承是组合的天敌**：当你手头有一个继承自 `RAGAgent` 的客服类和一个继承自 `SQLAgent` 的账单类时，Python 的多重继承菱形问题与内部硬编码的 `_reply` 循环会让合并变成一场噩梦。

通过对 **AgentScope 2.0 (`v2.0.12`)** 核心源码的深入拆解，我们发现它在架构上完成了一次彻底的**“去继承化、微内核化”革命**：全框架收敛为唯一的统一智能体类 `agentscope.agent.Agent`，并将所有可变维度剥离为**六个正交的插槽契约（Orthogonal Contracts）**。

```mermaid
flowchart TB
    subgraph L6["L6 声明式插件微内核层 (AgentPluginHost / PluginManifest / TeardownLedger)"]
        direction LR
        P1["esp_knowledge_plugin\n(现成仓库 ESPAgent)"]
        P2["acgs_governance_plugin\n(开源仓库 agentscope-acgs)"]
        P3["skills_pack_plugin\n(开源仓库 agentscope-ai/skills)"]
        P4["finops_analytics_plugin\n(自研账单+风控原型)"]
        P5["workorder_hitl_plugin\n(自研高敏工单 HITL 原型)"]
    end

    subgraph L5["L5 跨进程协议联邦层 (Cross-Process Protocol Federation)"]
        A2A["A2A 1.0 协议联邦\n(AgentCard + JSON-RPC + A2AAgent)"]
        MCP["MCP 2.0 工具协议\n(Stdio / Streamable-HTTP MCPClient)"]
    end

    subgraph L4["L4 应用与服务网关层 (Application & ASGI Gateway)"]
        MOUNT["模式 4A: FastAPI 子应用反向挂载\n(/esp + /finops 独立自治)"]
        FACADE["模式 4B: 统一对话门面与异构 SSE 流桥接\n(/gateway/chat/stream)"]
    end

    subgraph L3["L3 专职智能体编排层 (Multi-Agent Pipeline & SOP)"]
        TEAM["TeamPipeline\n(星型并发扇出 + HITL reply_id 穿透)"]
        GOAL["GoalPipeline\n(Executor-Verifier 对抗收敛闭环)"]
        SOP_E["SOPEngine\n(里程碑 Handover 状态机)"]
    end

    subgraph L2["L2 横切切面层 (MiddlewareBase 6+1 钩子洋葱链)"]
        MW["on_system_prompt / on_reply / on_reasoning / on_check_permission / on_acting / on_model_call"]
    end

    subgraph L1["L1 功能原子层 (Toolkit 渐进式能力底座)"]
        TK["FunctionTool + ToolGroup (reset_tools 按需激活) + LocalSkillLoader (SkillViewer) + MCPTool"]
    end

    L6 --> L5 & L4 & L3 & L2 & L1
    L5 --> L3 & L1
    L4 --> L3
    L3 --> L2
    L2 --> L1
```
*图 1-1：基于 AgentScope 2.0 探索提炼的“六层智能体合并与插件化金字塔”全景架构图*

如上图所示，正因为 AgentScope 2.0 在内核层做到了**职责正交**，我们才得以在六个截然不同的粒度层次上进行自由组合：
- **向下沉（L1 ~ L2）**：在**同一个 `Agent` 实例内部**，通过 `Toolkit` 聚合工具/技能/MCP，通过 `MiddlewareBase` 织入安全、预算与清洗逻辑；
- **平铺扩（L3）**：在**同一个 Python 进程内部**，让多个保有独立上下文（`AgentState`）的专职 `Agent` 通过 `TeamPipeline`、`GoalPipeline` 或 `SOPEngine` 协同；
- **向上浮（L4 ~ L5）**：在**不同 Web 应用、不同微服务乃至不同编程语言之间**，通过 FastAPI 网关流桥接、MCP 协议或 A2A 1.0 协议实现跨进程联邦；
- **平台化（L6）**：引入声明式清单（`PluginManifest`）与可撤销账本（`TeardownLedger`），把前五层统统变成**支持依赖拓扑解析与在线热插拔的标准插件包**。

---

## 二、实践准备：真实仓库筛选与典型功能矩阵构建

为了让探索结论具备绝对的工程说服力（拒绝纸上谈兵的伪代码），我们遵循**“优先寻找真实合规仓库零侵入合并 + 针对空白象限自主编写高代表性专职 Agent”**的原则，在 GitHub 与工作区中完成了如下样本组建（完整工程已落地于仓库 `Sun2030/Agent-Plugin`）：

### 2.1 纳入合并实验的 4 个真实代码仓库

1. **`Sun2030/ESPAgent`（内部现成完整仓库）**：
   - **技术栈**：`agentscope>=2.0.12` + FastAPI + SQLAlchemy Async。
   - **提取资产**：双路知识检索工具构建器 `build_knowledge_toolkit`、思考标签剥离切面 `ThinkTagCleanMiddleware`、流式缓冲规则预检切面 `BufferedDraftPrecheckMiddleware`、主链路编排器 `CustomerServiceOrchestrator` 以及完整 Web 实例 `create_esp_app()`。
2. **`acgs-ai/agentscope-acgs`（GitHub 外部开源仓库，Apache-2.0）**：
   - **定位**：专为 AgentScope 2.0 编写的宪法级工具治理中间件（本地实测其自带的 180 个单元测试全部通过）。
   - **提取资产**：`ACGSMiddleware`，同时拦截 `on_check_permission` 与 `on_acting` 两个生命周期钩子，防止模型执行破坏性调用或篡改已审批参数（防 TOCTOU 攻击）。
3. **`agentscope-ai/skills`（AgentScope 官方生态技能库）**：
   - **定位**：基于 Markdown YAML Frontmatter（`SKILL.md`）的标准声明式技能集合。
   - **提取资产**：`make_plan`（多步计划制定规约）与 `QA_source_index`（多源知识引证规约）。
4. **`agentscope-ai/QwenPaw`（38.5k★ 旗舰 AgentScope 2.0 应用仓库）**：
   - **定位**：作为 L6 插件微内核的架构对标蓝本，我们深入研读了其 `src/qwenpaw/plugins/` 下的 `PluginManifest`、`PluginContext` 世代栅栏与 `_contributions.py` 可撤销注册表设计。

### 2.2 自主编写的 3 类互补典型功能 Agent 与独立 MCP 服务

由于现成仓库主要覆盖了“知识问答（RAG）”与“安全治理切面”，为了覆盖企业级智能体最完整的四大业务象限，我们自主编写了三个高内聚的典型专职智能体与一个独立子进程 MCP 服务：

```mermaid
flowchart LR
    subgraph Q1["象限一：非结构化制度问答 (现成仓库)"]
        ESP["esp_policy_expert\n(源自 ESPAgent 双路知识库)"]
    end
    subgraph Q2["象限二：结构化数据洞察 (自研典型原型)"]
        BILL["billing_analyst\n(实时消费账单聚合 + 异常检测)\n+ finops_billing_mcp_server (Stdio)"]
    end
    subgraph Q3["象限三：确定性规则测算与复核 (自研典型原型)"]
        RISK["risk_auditor & compliance_verifier\n(四维授信敞口压测 + 独立复核官)"]
    end
    subgraph Q4["象限四：高敏事务写操作 (自研典型原型)"]
        WO["workorder_executor\n(提交调额工单 + 原生 ASK 人工确认)"]
    end

    ESP --- BILL
    RISK --- WO
```
*图 2-1：现成仓库与自研典型 Agent 构成的企业四大互补能力象限*

所有实践代码均在 **真实 AgentScope `v2.0.12` 内核（Python `3.12.16`）** 上运行通过，并由 [`experiments/run_all_explorations.py`](../experiments/run_all_explorations.py) 自动采集生成实测证据文件 [`docs/evidence/exploration_evidence.json`](evidence/exploration_evidence.json)。下面我们逐层揭开探索过程与硬核发现。

---

## 三、L1 功能原子层合并：单智能体内的“渐进式能力组装”

**核心问题**：如果业务场景相对聚焦，我们只想用**一个 `Agent`** 同时拥有 `ESPAgent` 的查手册能力、财务系统的查账单能力、风控试算能力以及外部 MCP 服务能力，该怎么合？

### 3.1 平铺合并（Flat Merge） vs 渐进披露合并（Progressive Merge）

最直观的做法是把四个模块的 `FunctionTool` 全部塞进 `Toolkit(tools=[...])` 的默认 `"basic"` 组。但 AgentScope 2.0 在 `Toolkit` 中提供了一套精妙得多的 **“二级按需装载机制”**：
- **工具分组懒加载（`ToolGroup` + 内置元工具 `reset_tools`）**：非 `"basic"` 组的工具在初始状态下对大模型不可见；框架自动注入一个名为 `reset_tools` 的元工具，把各组的 `description` 变成布尔开关参数。模型判断需要某领域能力时，先调 `reset_tools(esp_knowledge=True, finops_billing=True)` 动态挂载该组工具 Schema。
- **技能文档懒加载（`LocalSkillLoader` + 内置查看器 `Skill`）**：系统提示词中仅注入每个 `SKILL.md` 的百字摘要（`<name>` 与 `<description>`），模型需要遵循具体 SOP 时再调用 `Skill(skill_name="card_finops_triage")` 读取全文。

```mermaid
sequenceDiagram
    autonumber
    actor U as 企业授权人
    participant A as Progressive Agent
    participant TK as AgentScope 2.0 Toolkit
    participant MCP as 子进程 FinOps MCP Server

    U->>A: 查张伟本月账单，并告知如何申请临时额度？
    Note over A,TK: Turn 0 仅暴露 2 个轻量元工具 ["Skill", "reset_tools"] (1,740 Bytes)；高危写操作组 workorder_ops 处于物理隐藏态
    A->>TK: 并行调用 Skill(card_finops_triage) + reset_tools(esp_knowledge=True, finops_billing=True)
    TK-->>A: 返回分诊规范全文 + 激活双业务组工具 Schema
    Note over A,TK: Turn 1 动态暴露 7 个相关只读工具，workorder_ops 仍保持隔离
    par 双域并行取数
        A->>TK: search_standard_qa("员工商务卡临时额度申请审批生效")
        A->>MCP: stdio JSON-RPC 调用 mcp_query_corp_card_ledger("CORP8801", "EMP_ZHANG")
    end
    TK-->>A: STD-QA-TEMP-LIMIT-001 权威话术
    MCP-->>A: 固定额度2万 / 已用1.85万 / 逾期0 / 企业池余19万
    A-->>U: 综合账务实情与企服平台审批生效指引
```
*图 3-1：L1 渐进式能力激活与跨进程 Stdio MCP 融合调用时序图*

### 3.2 实操证据与三个源码级“踩坑”发现

运行 [`l1_capability_merge.py`](../src/agent_plugin/layers/l1_capability_merge.py) 后，我们从底层 `ChatModelBase._call_api` 截获了真实的 Schema 字节开销对比（见 `exploration_evidence.json` 第 16~70 行）：

| 合并方式 | 首轮暴露工具列表 | 首轮 Schema 体积 | 高危工单工具是否暴露 | 实测结论 |
| :--- | :--- | :---: | :---: | :--- |
| **全量平铺合并 (`Flat`)** | 一次性暴露全部 7 个跨仓业务工具 | `3,832 Bytes` | ❌ **暴露**（存在误触风险） | 随着接入仓库增加，首轮 Token 呈线性膨胀 |
| **渐进分组+技能 (`Progressive`)** | 仅 `["Skill", "reset_tools"]` | **`1,740 Bytes`** | ✅ **完全隔离未暴露** | **首轮 Schema 体积直降 54.59%**（接入 30+ 工具时降幅超 85%） |

更重要的是，在真实跑通 L1 实验的过程中，我们踩中并定位了 **3 个看文档绝对发现不了的源码级细节**：

> **🔍 实证踩坑 #1：内置元工具的 Python 类名与暴露给模型的函数名不一致**
> 在 AgentScope 2.0 源码中，元工具类名为 `ResetTools`（`_builtin/_meta.py`）和 `SkillViewer`（`_builtin/_skill.py`）。起初我们在确定性策略里按类名匹配 `"ResetTools"`，结果发现工具始终未被触发！打印 `call_traces[0].exposed_tool_names` 才发现，它们注册到 Schema 中的真实 `name` 属性分别是小写下划线 **`"reset_tools"`** 与首字母大写 **`"Skill"`**。

> **🔍 实证踩坑 #2：外部 MCP 工具默认带有“零信任 `ASK` 锁”**
> 当我们通过 `MCPClient(name="finops_stdio_mcp", is_stateful=True, mcp_config=StdioMCPConfig(...))` 拉起独立子进程 [`finops_billing_mcp_server.py`](../mcp_servers/finops_billing_mcp_server.py) 后：
> 1. 工具名被自动加上了双重命名空间前缀：`mcp__finops_stdio_mcp__mcp_query_corp_card_ledger`；
> 2. 首次运行 `mcp_agent.reply(...)` 时，模型没有返回账单结果，而是直接挂起返回了：
>    `"I'm waiting for your permission or the external execution to finish."`
> **根因剖析**：AgentScope 2.0 的 `PermissionEngine` 默认将外部 MCP 视为不可信源（`PermissionMode.DEFAULT` 下触发 `ASK` 人工确认）。对于受信任的企业内网微服务 MCP，必须显式为该工具前缀配置 `PermissionRule(behavior=ALLOW)` 或将只读查询 Agent 设为 `PermissionMode.BYPASS`。

> **🔍 实证踩坑 #3（高危）：原生 `Toolkit` 跨模块同名工具“静默覆盖”漏洞**
> 假设账单团队和风控团队各自开发了名为 `query_records` 的工具，哪怕我们把它们分别放进 `ToolGroup("billing_grp")` 和 `ToolGroup("risk_grp")`，一旦两个组同时被激活，终端立刻打出如下真实日志：
> ```text
> WARNING | _toolkit:_get_available_tools:543 - Duplicate tool name 'query_records' found in group 'risk_grp', overwriting it.
> ```
> 翻看 `agentscope/tool/_toolkit.py` 第 541~552 行源码，`_get_available_tools` 使用扁平字典 `available_tools[tool.name] = ...` 汇总所有激活组工具！这意味着后注册的 `risk_grp` **静默覆盖**了 `billing_grp` 的同名工具（实测调用返回 `{"source": "risk_domain"}`）。这也直接催生了我们在第六章 L6 微内核中设计自动命名空间前缀隔离机制。

---

## 四、L2 横切切面层插拔：6+1 钩子洋葱模型与“错序误伤定律”

**核心问题**：如何把外部安全团队的仓库（`acgs-ai/agentscope-acgs`）和 `ESPAgent` 里的输出净水逻辑（剥离 `<think>`、拦截未证实章节号泄露）像“外挂滤镜”一样装到任意新 Agent 上，而**不改新 Agent 一行代码**？

### 4.1 `MiddlewareBase` 的“6 洋葱 + 1 管道”混合架构

阅读 `agentscope/middleware/_base.py` 与 `agentscope/agent/_agent.py`（第 948~976 行及第 3351 行），我们梳理出 AgentScope 2.0 切面系统的真实执行模型——它**并非全部都是洋葱模型**，而是 **6 个洋葱钩子（Onion Hooks）+ 1 个线性变换钩子（Transformer Hook）**：

```mermaid
flowchart LR
    subgraph Sequential["线性管道钩子 (无 next_handler)"]
        SP0["原始 system_prompt"] --> SP1["MW_Outer.on_system_prompt"] --> SP2["MW_Inner.on_system_prompt"]
    end

    subgraph Onion["洋葱包裹钩子 (含 next_handler 协程生成器)"]
        direction TB
        O_IN["1. MW_Outer 进入\n(on_reply / on_check_permission / on_acting)"] --> I_IN["2. MW_Inner 进入"]
        I_IN --> CORE["3. Agent 内核推理 / 工具真实 I/O"]
        CORE --> I_OUT["4. MW_Inner 退出\n(先拿到内部流与最终 Msg)"]
        I_OUT --> O_OUT["5. MW_Outer 退出\n(看到经内层处理后的产物)"]
    end
```
*图 4-1：AgentScope 2.0 中间件的“线性变换 + 洋葱包裹”双态执行机理图*

我们在 [`l2_middleware_stack.py`](../src/agent_plugin/layers/l2_middleware_stack.py) 中编写了探针 `OnionTraceProbeMiddleware`，实测抓取到单轮工具调用的 **20 步真实钩子轨迹**（节选自 `exploration_evidence.json` 第 96~117 行）：
```text
MW_Outer:on_reply:enter
  -> MW_Inner:on_reply:enter
    -> MW_Outer:on_system_prompt:transform -> MW_Inner:on_system_prompt:transform
    -> MW_Outer:on_check_permission:enter
      -> MW_Inner:on_check_permission:enter
      <- MW_Inner:on_check_permission:exit->allow
    <- MW_Outer:on_check_permission:exit->allow
    -> MW_Outer:on_acting:enter -> MW_Inner:on_acting:enter -> [Tool I/O] -> MW_Inner:on_acting:exit -> MW_Outer:on_acting:exit
  <- MW_Inner:on_reply:exit
<- MW_Outer:on_reply:exit
```

### 4.2 跨三方仓库中间件叠加实测

我们将来自三个完全独立来源的中间件组装到同一个运维工单 Agent 上：
1. **外层安全门禁**：外部开源库 `ACGSMiddleware`（配置金融宪法规则 `FIN-SAFE-001` 禁删库、`FIN-GOV-003` 大额调额强制复核）；
2. **中层成本熔断**：框架内置 `ReplyBudgetControlMiddleware(token_budget=50)`；
3. **内层净水与预检**：`ESPAgent` 仓库的 `BufferedDraftPrecheckMiddleware` + `ThinkTagCleanMiddleware`。

**三项硬核实测结果全部命中预期**：
- **高危 SQL 零接触拦截**：当模型尝试调用 `execute_raw_admin_sql(sql="DROP TABLE t_card_ledger; --")` 时，`ACGSMiddleware` 在 `on_check_permission` 直接返回 `DENY`，工具函数体一行都未执行；即便攻击者绕过权限检查，`ACGSMiddleware.on_acting` 还会二次核对 `(id(agent), tool_call.id) -> (name, input)` 签名防篡改！
- **无锁工具零侵入升级 HITL**：底层工具原本设为 `require_human_confirm=False`（默认 `ALLOW`），挂载 `ACGSMiddleware` 后自动捕获 `submit_limit_adjustment_order` 并升级抛出 `RequireUserConfirmEvent`（带 `bypass_immune=True` 免疫批量放行）！
- **超预算强制收敛**：首轮工具调用消耗 Token 超出阈值 50 后，`ReplyBudgetControlMiddleware` 在第二轮自动向模型注入 `<system-reminder>` 并将 `tool_choice` 从 `"auto"` 强行锁死为 `"none"`，阻止无限循环调工具。

### 4.3 实证踩坑 #4：中间件顺序写反引发的“思维链误伤惨案”

在合并 `ESPAgent` 的两个中间件时，我们复现了一个极易踩中的反直觉陷阱。假设模型输出了如下带自省标签的流式文本：
> `<think>提醒自己：绝不能写按常规逻辑推测，也不要泄露见第3.2节！</think>企业管理员可在【卡片管理】->【额度管理】发起临时调额...`

请对比以下两种注册顺序的实测结果（`exploration_evidence.json` 第 91~95 行）：

| 注册数组 `middlewares=[...]` | 谁先处理最终 `Msg`？（出栈序） | 实测 `precheck_violations` | 原因剖析 |
| :--- | :--- | :--- | :--- |
| ❌ `[ThinkTagClean, BufferedDraftPrecheck]` | 内层 `Precheck` **先执行** | `["leaked_manual_section_number"]`（**误判好稿为违规！**） | 洋葱回程由内向外！内层 `Precheck` 拿到的是还没剥离 `<think>` 的原始消息，把模型在 `<think>` 里自我提醒的“第3.2节”当成了对客泄露！ |
| ✅ `[BufferedDraftPrecheck, ThinkTagClean]` | 内层 `ThinkTagClean` **先剥干净 `<think>`** | **`[]`（零误报通过！）** | 内层先将 `Msg.content` 清洗为纯对客正文再向外 `yield`，外层预检器看到的永远是干净成稿！ |

由此我们提炼出 **AgentScope 2.0 企业级切面优先级黄金栈**（已固化进 L6 微内核 `priority` 机制）：
`Prio 10: 安全宪法门禁 (ACGS)` → `Prio 30: 动态模型路由/Token预算` → `Prio 50: 记忆/RAG注入` → `Prio 80: 成稿合规预检` → `Prio 90 (最内层): <think>剥离与格式清洗`。

---

## 五、L3 专职智能体编排层组合：三大进程内多 Agent 协同拓扑

当单个 Agent 的系统提示词职责互相冲突（例如既要扮演宽松发散的推荐助手，又要扮演严苛挑刺的合规审计官），或者子任务之间存在高并发多跳工具调用时，就应当上升到 **L3 专职智能体编排层**。

我们在 [`l3_orchestration_topologies.py`](../src/agent_plugin/layers/l3_orchestration_topologies.py) 中，将 `esp_policy_expert`（现成仓库）与 `billing_analyst`、`risk_auditor`、`workorder_executor`（自研专职）按 AgentScope 2.0 原生提供的**三种标准拓扑**进行了同题对比实验：

```mermaid
flowchart TB
    subgraph T1["拓扑 3A: TeamPipeline (星型主从并发 + 上下文隔离 + HITL 穿透)"]
        L["Leader: super_concierge"]
        L -- "1. 并行 TeamAssign" --> M1["esp_policy_expert"] & M2["billing_analyst"] & M3["risk_auditor"]
        L -- "2. 串行 TeamAssign" --> M4["workorder_executor\n(触发 ASK 人工确认)"]
    end

    subgraph T2["拓扑 3B: GoalPipeline (Executor-Verifier 对抗核验闭环)"]
        EX["draft_executor"] -- "提交结构化报告" --> VF["compliance_verifier"]
        VF -- "fail + 靶向整改指令" --> EX
    end

    subgraph T3["拓扑 3C: SOPEngine (确定性里程碑契约交接状态机)"]
        S1["Milestone 1: 政策核验\n(Executor + Verifier)"] -- "<handover> 纯文本契约" --> S2["Milestone 2: 风控联审\n(Executor + Verifier)"] -- "<handover> 纯文本契约" --> S3["Milestone 3: 工单创建\n(Executor + Verifier)"]
    end
```
*图 5-1：AgentScope 2.0 三大内置多智能体组合拓扑结构对比图*

### 5.1 实测亮点一：`TeamPipeline` 的上下文物理隔离与深层 HITL `reply_id` 精准穿透

很多人担心主从多智能体一旦里层的子智能体挂起等待人工审批（HITL），整条调用栈就会断掉。我们在 `TeamPipeline` 实测中完整验证了其精妙的异步事件路由设计：
1. **首轮三路并发与上下文降噪**：Leader 在同一轮同时发出 3 个 `TeamAssign` 工具调用，框架自动使用 `asyncio` 并发拉起政策、账单、风控三个子智能体。实测跑完后，4 个子成员内部累计产生了 **8 条消息（含冗长 JSON 工具返回）**，而 Leader 的 `state.context` 中仅有 **2 条高浓缩汇总消息（上下文体积压缩 75%）**！
2. **深层子智能体人工确认挂起与精准唤醒**：第 2 轮 Leader 委派 `workorder_executor` 调用 `submit_limit_adjustment_order` 时，子成员抛出 `RequireUserConfirmEvent(reply_id="c5c05d65...")`，Leader 自动驻留（Parked）在该委派上，外层流优雅结束（无协程泄漏阻塞）。随后前端只需把用户的审批结果组装为：
   ```python
   UserConfirmResultEvent(
       reply_id=parked_confirm_event.reply_id,
       confirm_results=[ConfirmResult(confirmed=True, tool_call=tc) for tc in parked_confirm_event.tool_calls],
   )
   ```
   直接喂回顶层 `team.reply_stream(...)`，`TeamPipeline` 自动按 `reply_id` 将确认事件路由给深层的 `workorder_executor`，生成工单 `ORD-LIMIT-9CBE3C90` 并将结果无缝交还给 Leader 收尾！

### 5.2 实测亮点二：`GoalPipeline` 对抗纠偏与 `SOPEngine` 跨进程状态持久化

- **`GoalPipeline` 实测**：我们让 `draft_executor` 在第一稿中故意漏写“须经企业授权复核员审批通过方可实时生效”以及“¥190,000 授信池对账依据”。独立 `compliance_verifier` 立即输出结构化裁决 `{"result": "fail", "message": "合规打回：答复草稿遗漏了核心风控前提..."}`；Executor 在第 2 轮自动吸收整改意见补齐要素，历经 **4 个 Agent 回合（1 次打回迭代）** 收敛通过！
- **`SOPEngine` 实测**：对于金融开户、调额审批这类**绝对不允许大模型自由跳过步骤**的强规程业务，`SOPEngine` 要求每个里程碑由独立的 `(executor, verifier)` 对组成，且上下游之间**不共享任何文件或历史对话**，仅通过 `<handover from="Milestone1_Policy">...</handover>` 传递经核验的净水结论。整个运行状态 `SOPRunState` 可随时 `model_dump()` 存入数据库，进程重启后零损续跑。

---

## 六、L4 应用网关层与 L5 跨进程协议联邦层：跨越单体仓库与网络边界

在真实的集团研发环境中，`ESPAgent` 往往已经作为一个独立的 FastAPI 容器在线运行，甚至其他部门的 Agent 是用 Java（`agentscope-java`）或 Go（`agentscope-go`）开发的。此时强行做 Python 代码级合并既不现实也不合理，我们需要 **L4 应用网关层** 与 **L5 跨进程协议联邦层**。

### 6.1 L4 应用网关层合并：反向路由挂载（4A） vs 统一异构流门面（4B）

在 [`l4_app_gateway_merge.py`](../src/agent_plugin/layers/l4_app_gateway_merge.py) 中，我们直接引入 `ESPAgent` 仓库原生的 `create_esp_app()` 实例与新建的 `FinOpsAnalyticsApp`，在同一个网关中同时实现了两种融合架构：

```mermaid
flowchart LR
    FE["统一前端工作台"]
    subgraph GW["Enterprise SuperAgent FastAPI Gateway"]
        direction TB
        M4A_1["/esp/* 反向挂载"]
        M4A_2["/finops/* 反向挂载"]
        M4B["/gateway/chat/stream\n统一意图分流 + 异构 SSE 帧归一化器"]
    end
    ESP_APP["现成仓库 ESPAgent App\n(自定义缓冲帧: session_id/progress/message/end)"]
    FIN_APP["自研 FinOps Agent App\n(原生增量流: TextBlockDeltaEvent)"]

    FE -- "模式 4A: 独立面板直连" --> M4A_1 --> ESP_APP
    FE -- "模式 4A: 独立面板直连" --> M4A_2 --> FIN_APP
    FE -- "模式 4B: 单一对话框复合提问" --> M4B
    M4B -- "1. 实时流式吐字" --> FIN_APP
    M4B -- "2. 受控缓冲整轮下发" --> ESP_APP
```
*图 6-1：L4 应用层双模式合并架构（解决缓冲整轮 SSE 与逐字流式 SSE 的协议鸿沟）*

**核心技术难点突破——异构流式协议归一化**：
`ESPAgent` 为了防止错答外泄，采用的是**服务端流式缓冲 + 校验落库后整轮下发 `message` 帧**；而 `FinOps` 智能体采用的是 AgentScope 原生 `TextBlockDeltaEvent` **逐块流式吐字**。我们在 `/gateway/chat/stream` 中设计了 `UnifiedSSEEnvelope` 信封协议，面对复合提问 *“先查一下张伟这月账单，再告诉我怎么给他申请临时额度及何时审批生效？”* 时，网关自动识别出 `["finops_agent", "esp_agent"]` 双后端，先实时透传账单分析的增量 `delta` 事件，再平滑衔接 `ESPAgent` 的 `progress` 保活帧与已核验 `final_message` 帧，单轮共平稳下发 **17 个标准归一化 SSE 事件**，HTTP 200 零改造兼容原仓库！

### 6.2 L5 跨进程协议联邦层：A2A 1.0 远端化与源码级类型壁垒破局

当多个 Agent 部署在不同集群甚至由不同语言编写时，Google 与 Linux 基金会推动的 **A2A (Agent-to-Agent) 1.0 协议** 成为了跨网智能体联邦的事实标准。

我们在 [`l5_protocol_federation.py`](../src/agent_plugin/layers/l5_protocol_federation.py) 中，将 `ESPAgent` 的核心编排器包装为标准 A2A 1.0 服务端（自动暴露 `/.well-known/agent-card.json` 能力名片与 JSON-RPC 流式 `TaskArtifactUpdate` 接口），并在主控端使用 AgentScope 2.0 原生 `A2AAgent` 连接。

> **🔍 实证踩坑 #5：`A2AAgent` 无法直接塞进 `TeamPipeline` 或 `SOPEngine` 的类型契约壁垒！**
> 在实测中，当我们试图把连接成功的远端 `direct_a2a_agent = A2AAgent(card)` 直接作为团队成员传给 `TeamMember(agent=direct_a2a_agent, description="远端客服")` 时，Pydantic 当场抛出了校验异常（见 `exploration_evidence.json` 第 222~226 行）：
> ```text
> ValidationError: Input should be an instance of Agent
> ```
> **深度源码溯源**：
> 1. 打开 `agentscope/agent/_a2a_agent.py` 第 192 行，官方注释明确写道：*`This class intentionally provides Agent-like interaction methods without inheriting agentscope.agent.Agent`*——因为远端 Agent 没有本地模型、本地 `Toolkit` 和本地 `AgentState`；
> 2. 而 `agentscope/pipeline/_team_pipeline.py` 第 44 行将 `TeamMember.agent` 强类型声明为名义类型 `Agent`（并在内部访问 `member.agent.state.has_awaiting_tool_calls(...)`）；同时 `A2AAgent.reply_stream` 也不接受 `SOPStep` 所需的 `structured_schema` 参数！
>
> **标准破局方案**：我们在 `l5_protocol_federation.py` 中实现了通用的 **`build_a2a_delegation_tool(card, httpx_client)` 桥接器**，将远端 `A2AAgent` 包装为一枚并发安全的只读 `FunctionTool`。如此一来，任何本地 `Agent` 或 `TeamPipeline` 总控都能在同一轮推理中，**一边调本地数据库查账单，一边通过 JSON-RPC 流式并发调用远端 `ESPAgentRemotePeer` 查制度**！

在此基础上，我们也得以给出清晰的 **MCP vs A2A 跨进程边界黄金定律**：
- **选 MCP (`Toolkit(mcps=[...])`)**：当远端提供的是**确定性函数、数据库查询、API 操作等无自主推理循环的原子工具**时，走 MCP 协议挂载到 L1；
- **选 A2A (`A2AAgent` + DelegationTool)**：当远端本身就是一个**拥有私有知识库、多步状态机、自我反思核验闭环（如 `ESPAgent` 内部的双路检索+草稿修复闭环）且不希望向调用方暴露内部 Prompt 和数据库凭证的自治领域专家**时，走 A2A 1.0 协议联邦！

---

## 七、L6 终极升维：打造声明式热插拔插件微内核（`AgentPluginHost`）

走完 L1 到 L5，一个终极工程架构问题浮出水面：
**能不能设计一套统一的插件微内核，让业务团队每次开发新能力时，只需交出一个带 `plugin.json` 的独立文件夹，宿主就能自动完成依赖排序、同名防冲突、权限沙箱校验、一键合成为任意运行形态，甚至支持线上零停机一键热卸载？**

参考 `agentscope-ai/QwenPaw` 的插件体系设计，我们在 [`src/agent_plugin/microkernel/`](../src/agent_plugin/microkernel/) 下自主实现了不到 500 行却五脏俱全的 **`AgentPluginHost` 微内核引擎**。

### 7.1 微内核三大核心设计原语

```mermaid
stateDiagram-v2
    [*] --> Discovered: 扫描 plugins/*/plugin.json\n校验 PluginManifest
    Discovered --> TopoSorted: Kahn 拓扑排序 requires\n(检出缺失依赖或循环环路立即阻断)
    TopoSorted --> Active: 分配唯一世代号 generation\n创建受控 PluginContext + TeardownLedger
    Active --> Synthesized: 一核四态编译输出\n(单Agent / TeamPipeline / SOPEngine / FastAPI网关)
    Synthesized --> Active: 持续服务在线流量
    Active --> Unloading: 收到 DELETE /plugins/{id}\n前置检查无下游活跃插件依赖
    Unloading --> Disposed: 按 LIFO 逆序执行 TeardownLedger\n清空工具/切面/子Agent/HTTP路由(即刻404)
    Disposed --> [*]: 世代栅栏封锁旧句柄\n残留引用再写入抛 StalePluginContextError
```
*图 7-1：`AgentPluginHost` 插件全生命周期状态机与安全栅栏流转图*

1. **声明式清单与最小权限沙箱（[`manifest.py`](../src/agent_plugin/microkernel/manifest.py) & [`context.py`](../src/agent_plugin/microkernel/context.py)）**：
   每个插件必须在 `plugin.json` 中显式声明 `capabilities`（如 `["skills"]` 或 `["middlewares", "http_routes"]`）和前置依赖 `requires`。插件的 `register(ctx)` 拿不到宿主内部字典，只能调用 `PluginContext`。实测当 `skills_pack_plugin` 越权调用 `ctx.register_tool(...)` 时，微内核立即抛出：
   `CapabilityDeniedError: 插件 'skills_pack_plugin' 未在 manifest.capabilities 中声明 'tools' 权限`。
2. **智能命名空间防冲突（治愈 L1 静默覆盖顽疾）**：
   当 `conflict_policy="namespace"` 时，微内核在注册期自动扫描全局与同批次工具名。在 `finops_analytics_plugin` 同时合并账单与风控两个同名 `query_records` 工具时，微内核自动将后者重命名为 `finops_analytics_plugin__query_records`（见 `exploration_evidence.json` 第 315~324 行），两个工具均完整保留、零覆盖警告！
3. **可撤销账本（[`TeardownLedger`](../src/agent_plugin/microkernel/ledger.py)）与世代栅栏（Generation Fencing）**：
   插件注册的每一项工具组、中间件、子智能体、SOP 步骤乃至 FastAPI 子路由，都会自动向该插件专属的 `TeardownLedger` 压入一条反向销毁闭包，并绑定单调递增的 `generation` 编号。

### 7.2 “一核五插件”实测全链路举证

我们在 [`plugins/`](../plugins/) 目录下封装了 5 个真实插件包，形成有向无环依赖图（`workorder_hitl_plugin` 同时强依赖安全底座 `acgs_governance_plugin` 与前置风控 `finops_analytics_plugin`）。运行 [`l6_plugin_microkernel.py`](../src/agent_plugin/layers/l6_plugin_microkernel.py) 的实测证据如下（摘自 `exploration_evidence.json` 第 232~354 行）：

1. **自动拓扑排序装载顺序**：
   `["acgs_governance_plugin", "esp_knowledge_plugin", "skills_pack_plugin", "finops_analytics_plugin", "workorder_hitl_plugin"]`——安全底座与基础设置永远最先就位，高敏工单永远最后挂载。
2. **切面优先级确定性编排**：
   宿主自动按 `priority` 升序排出 `["10:acgs_governance_plugin.acgs_constitution_guard", "80:esp_knowledge_plugin.esp_think_strip", "90:esp_knowledge_plugin.esp_draft_precheck"]`，彻底杜绝人工拼装数组顺序写反。
3. **反向依赖防误删安全锁**：
   当高敏写操作插件 `workorder_hitl_plugin` 仍在线时，尝试卸载安全插件 `acgs_governance_plugin`，宿主立即拒绝并报错：
   `DependencyResolutionError: 禁止卸载插件 'acgs_governance_plugin'：仍被活跃插件 ['workorder_hitl_plugin'] 依赖`——**从根源上杜绝了“工单还在裸奔，安全门禁却被运维误删”的生产事故！**
4. **毫秒级在线热卸载与世代防悬空**：
   通过管理接口发起 `DELETE /plugins/workorder_hitl_plugin` 后：
   - 账本按 LIFO 逆序精准回收 4 类资源：`["http_router:/workorders", "sop_step:workorder_step", "subagent:workorder_executor", "tool_group:workorder_ops"]`；
   - `GET /workorders/audit` 状态码瞬间由 `200` 变为 `404`（而旁路的 `/governance/rules` 仍稳稳返回 `200`）；
   - 外部残留的旧 `workorder_ctx` 句柄尝试再次写入时，立即被世代栅栏拦截：`StalePluginContextError: 插件 'workorder_hitl_plugin' (gen=5) 已卸载或失效，禁止继续操作宿主资源`。

---

## 八、架构师实战手册：多层次合并选型决策树与全景对照表

在实际项目中，绝不是“层次越高越好”（杀鸡焉用牛刀），而是要根据**组织边界、上下文耦合度、安全等级与运维诉求**选择最恰当的组合层。我们将全部实测经验浓缩为下面这张选型决策图与六维对照表：

```mermaid
flowchart TD
    START["我有多个 Agent 能力需要合并 / 组合"] --> Q1{"这些能力是否跨编程语言、\n跨网络隔离区或归属不同部门自治?"}
    Q1 -- "是" --> Q2{"远端是原子工具/DB查询，\n还是自带多步推理闭环的专家Agent?"}
    Q2 -- "无状态原子工具" --> CHOOSE_MCP["选 L1/L5: MCPClient\n(注意配置内网信任权限规则)"]
    Q2 -- "自治闭环专家 Agent" --> CHOOSE_A2A["选 L5: A2A 1.0 协议联邦\n(用 DelegationTool 桥接进本地主控)"]

    Q1 -- "否 (同Python技术栈)" --> Q3{"是否是已独立上线的多个 FastAPI 应用，\n只需在网关层统一对外提供服务?"}
    Q3 -- "是" --> CHOOSE_L4["选 L4: 应用网关层合并\n(简单共存用 app.mount，单窗口对话用 SSE 流归一化门面)"]

    Q3 -- "否 (进程内深度融合)" --> Q4{"是横切治理逻辑(安全/预算/清洗)，\n还是具体业务领域能力?"}
    Q4 -- "横切非功能性治理" --> CHOOSE_L2["选 L2: MiddlewareBase 洋葱切面\n(严格遵守外层门禁、内层清洗的优先级顺序)"]

    Q4 -- "具体业务领域能力" --> Q5{"各领域 System Prompt 是否冲突?\n或单次子任务会产生大量中间噪音?"}
    Q5 -- "不冲突、轻量工具(<15个)" --> CHOOSE_L1["选 L1: 单 Agent + ToolGroup(reset_tools) + Skill\n(首轮省 50%+ Schema Token，谨防同名工具覆盖)"]
    Q5 -- "Prompt冲突 / 重度多跳 / 强合规" --> Q6{"业务流程是灵活探索，\n还是固定里程碑强规程?"}
    Q6 -- "灵活主从派单" --> CHOOSE_TEAM["选 L3: TeamPipeline\n(支持并发扇出、75%上下文降噪与 HITL reply_id 穿透)"]
    Q6 -- "单目标反复打磨防幻觉" --> CHOOSE_GOAL["选 L3: GoalPipeline\n(Executor + Verifier 结构化打回闭环)"]
    Q6 -- "固定步骤强审计交接" --> CHOOSE_SOP["选 L3: SOPEngine\n(跨步骤 <handover> 契约隔离 + 状态可持久化)"]

    CHOOSE_L1 & CHOOSE_L2 & CHOOSE_TEAM & CHOOSE_SOP & CHOOSE_L4 --> Q7{"是否需要面向多团队共建插件生态、\n支持依赖拓扑检查与线上动态热插拔?"}
    Q7 -- "是 (平台化底座演进)" --> CHOOSE_L6["升维至 L6: AgentPluginHost 声明式微内核\n(PluginManifest + TeardownLedger + 一核四态合成)"]
```
*图 8-1：基于 AgentScope 2.0 的智能体合并与插件化架构选型决策树*

### 六大合并层次关键工程指标全景对照表

| 合并层次 | 核心原语 (AgentScope 2.0) | 上下文隔离度 | Token / 延迟特征 | 状态与权限边界 | 核心踩坑点与防护对策 |
| :--- | :--- | :---: | :--- | :--- | :--- |
| **L1 功能原子层** | `Toolkit` / `ToolGroup` / `reset_tools` / `Skill` / `MCPClient` | 低（共享单 `AgentState`） | 首轮 Schema 降 **54.59%**，激活需多 1 轮交互 | 工具级 `PermissionDecision` | 同名工具静默后写覆盖；MCP 默认 `ASK` 需显式配权限；认准 `reset_tools` 与 `Skill` 真名 |
| **L2 横切切面层** | `MiddlewareBase` (6 洋葱 + 1 管道) + `middle_context` | 共享消息流，私有状态存 `middle_context` | 规则切面近乎 **0ms**、**0 Token** | `on_check_permission` + `on_acting` 双保险防篡改 | 洋葱回程由内向外：`<think>` 清洗必须在最内层，合规门禁必须在最外层 |
| **L3 专职编排层** | `TeamPipeline` / `GoalPipeline` / `SOPEngine` | **高**（成员独立 `AgentState` 或 `<handover>` 隔离） | Leader 上下文降噪 **75%**；支持多成员并发 | 子成员 HITL 可经顶层按 `reply_id` 精准唤醒 | `GoalPipeline` 结构化结果存于 `reply_context.structured_output`；`SOP` 需传 `name` |
| **L4 应用网关层** | FastAPI `mount` + `StreamingResponse` 信封归一化 | **极高**（独立 `ServiceContainer` 与存储池） | 单跳内存 ASGI 转发开销 **<5ms** | 各子应用维持原有租户与幂等锁 | 必须用信封层对齐“缓冲整轮帧（如 ESPAgent）”与“逐字流式帧” |
| **L5 协议联邦层** | A2A 1.0 (`AgentCard` + `A2AAgent`) + Stdio/HTTP MCP | **物理级隔离**（跨进程 / 跨语言 / 零密钥共享） | 取决于 JSON-RPC 网络 RTT，支持流式分片 | 远端黑盒自治，调用方仅见能力卡与结果 | `A2AAgent` 不继承 `Agent`，不可直塞 `TeamMember`，须用 `DelegationTool` 桥接 |
| **L6 插件微内核层** | `PluginManifest` + `PluginContext` + `TeardownLedger` | 按需合成 L1~L4 任意隔离形态 | 启动期毫秒级拓扑解析，运行期零额外损耗 | `capabilities` 沙箱 + 反向依赖锁 + `generation` 栅栏 | 用 `namespace` 策略根治同名冲突，用 LIFO 账本保障热卸载零路由残留 |

---

## 九、结语与复现指引

回顾整场探索，**AgentScope 2.0 之所以能够支撑从“单智能体工具箱”一路平滑演进到“企业级可插拔数字员工微内核”**，根本原因在于它克制住了“大包大揽写死业务子类”的冲动，而是把 **能力发现（`Toolkit`/`Skill`/`MCP`）、行为拦截（`MiddlewareBase`）、状态容器（`AgentState`）、协同协议（`Pipeline`/`SOP`）与跨网通信（`A2AAgent`）** 拆解成了边界极其干净的标准件。

本文涉及的全部源码、5 个标准声明式插件包、Stdio MCP 服务、7 大自动化端到端测试组以及实测采集的 `exploration_evidence.json` 均已完整沉淀在 `Agent-Plugin` 仓库中：

```bash
# 在 Agent-Plugin 仓库根目录下：
# 1. 重跑 L1 ~ L6 全量实证实验并生成最新量化报告
OTEL_INSTRUMENTATION_A2A_SDK_ENABLED=false python3 experiments/run_all_explorations.py

# 2. 执行全套单元测试与架构边界回归验证
OTEL_INSTRUMENTATION_A2A_SDK_ENABLED=false python3 -m unittest discover -s tests -v
```

当你下一次面临“把两个智能体合起来”的需求时，不妨先打开第 8 章的决策树——选对层次，往往比写一千行胶水代码更重要。
