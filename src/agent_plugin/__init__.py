"""Agent-Plugin: Multi-Layer Agent Merging & Declarative Plugin Microkernel on AgentScope 2.0.

本仓库系统性探索并实践基于 AgentScope 2.0 (`v2.0.12`) 的六大层次智能体合并与插件化组合范式：
- L1 功能原子层合并 (`Toolkit` + `ToolGroup` + `ResetTools` + `LocalSkillLoader` + `MCPClient`)
- L2 横切切面层插拔 (`MiddlewareBase` 七钩子洋葱链：`ESPAgent` 中间件 + `agentscope-acgs` 宪法门禁 + 预算控制)
- L3 专职智能体编排层 (`TeamPipeline` 星型并发与 HITL 穿透 + `GoalPipeline` 对抗核验 + `SOPEngine` 里程碑交接)
- L4 应用与服务网关层 (FastAPI 子应用挂载合并 `ESPAgent` + 统一联邦意图路由与异构 SSE 流桥接)
- L5 跨进程协议联邦层 (A2A 1.0 `AgentCard`/JSON-RPC 远端化 `ESPAgent` + `A2AAgent` 类型边界适配 + Stdio MCP)
- L6 声明式插件微内核层 (`AgentPluginHost` + `PluginManifest` + `PluginContext` + `TeardownLedger` 按世代撤销与资源回收)
"""

from __future__ import annotations

__version__ = "0.1.0"
