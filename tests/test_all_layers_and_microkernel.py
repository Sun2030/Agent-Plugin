"""全覆盖自动化验收测试套件（同时兼容 `python -m unittest` 与 `pytest`）.

覆盖维度：
1. L1 功能原子层：`ToolGroup` + `ResetTools` 首轮 Schema 降幅验证、真实跨进程 Stdio MCP Server 调用、原生同名工具覆盖复现；
2. L2 横切切面层：`ACGSMiddleware` 拦截 `DROP TABLE`、`REVIEW` 动态升级 `ASK`、`ReplyBudgetControlMiddleware` 熔断、洋葱序错位对比；
3. L3 多智能体编排层：`TeamPipeline` 三路并发委派 + 上下文隔离 + 子成员 HITL `reply_id` 穿透唤醒、`GoalPipeline` 打回修复收敛、`SOPEngine` 三步里程碑交接；
4. L4 应用与服务网关层：`ESPAgent` 子应用零侵入挂载（`/esp/agent/chat`）+ 统一 `/gateway/chat/stream` 异构 SSE 流归一化；
5. L5 跨进程协议联邦层：A2A 1.0 `/.well-known/agent-card.json` 发现、`A2AAgent` 流式拉取、`TeamMember` 类型边界复现与 `DelegationTool` 跨网协同；
6. L6 声明式插件微内核层：Kahn 拓扑加载、环路检测、严格冲突拦截（`conflict_policy="error"`）vs 命名空间隔离（`namespace`）、最小权限白名单、反向依赖保护、热卸载即时 404 与世代栅栏 `StalePluginContextError`。
"""

from __future__ import annotations

import unittest

from agentscope.tool import FunctionTool

from agent_plugin.layers import (
    run_l1_exploration,
    run_l2_exploration,
    run_l3_exploration,
    run_l4_exploration,
    run_l5_exploration,
    run_l6_exploration,
)
from agent_plugin.microkernel import (
    AgentPluginHost,
    DependencyResolutionError,
    PluginConflictError,
    PluginManifest,
)


class TestMultiLayerAgentComposition(unittest.IsolatedAsyncioTestCase):
    async def test_l1_capability_toolkit_skill_and_stdio_mcp(self) -> None:
        res = await run_l1_exploration()
        flat_bytes = res["flat_merge"]["turn0_schema_bytes"]
        prog_bytes = res["progressive_merge"]["turn0_schema_bytes"]
        self.assertLess(prog_bytes, flat_bytes)
        self.assertGreater(res["progressive_merge"]["turn0_schema_reduction_pct"], 50.0)
        self.assertTrue(res["progressive_merge"]["workorder_tools_kept_isolated"])
        self.assertTrue(
            any("mcp_query_corp_card_ledger" in n for n in res["stdio_mcp_merge"]["discovered_mcp_tools"])
        )
        self.assertIn('"eligible": true', res["stdio_mcp_merge"]["mcp_reply"])
        # 验证复现了原生 Toolkit 后写覆盖先写现象
        self.assertEqual(
            res["pitfall_silent_collision"]["actual_winner_payload"]["source"],
            "risk_domain",
        )

    async def test_l2_middleware_stack_and_onion_ordering(self) -> None:
        res = await run_l2_exploration()
        self.assertIn("denied", res["acgs_hard_deny"]["final_reply"].lower())
        self.assertTrue(res["acgs_hard_deny"]["think_tag_stripped"])
        self.assertTrue(res["acgs_hard_deny"]["elapsed_ms_recorded"])
        self.assertEqual(
            res["acgs_zero_intrusion_hitl_escalation"]["escalated_confirm_events"],
            ["submit_limit_adjustment_order"],
        )
        self.assertEqual(res["budget_control_wrapup"]["call_2_forced_tool_choice"], "none")

        # 验证错序时 <think> 内部草稿字眼被误判违规，正序时零误报！
        wrong_v = res["pitfall_middleware_ordering"]["wrong_order_precheck_violations"]
        right_v = res["pitfall_middleware_ordering"]["right_order_precheck_violations"]
        self.assertGreater(len(wrong_v), 0)
        self.assertEqual(right_v, [])

        trace = res["pitfall_middleware_ordering"]["onion_execution_trace"]
        self.assertLess(trace.index("MW_Outer:on_reply:enter"), trace.index("MW_Inner:on_reply:enter"))
        self.assertLess(trace.index("MW_Inner:on_reply:exit"), trace.index("MW_Outer:on_reply:exit"))

    async def test_l3_team_goal_and_sop_orchestrations(self) -> None:
        res = await run_l3_exploration()
        self.assertEqual(res["team_pipeline"]["hitl_parked_on_tool"], "submit_limit_adjustment_order")
        self.assertTrue(res["team_pipeline"]["hitl_resumed_and_order_created"])
        self.assertLess(
            res["team_pipeline"]["leader_context_msg_count"],
            res["team_pipeline"]["isolated_members_total_msg_count"],
        )
        # GoalPipeline 首轮打回(_iters=1)、二轮通过 -> 共 4 个 Agent 回合 (Executor1->Verifier1->Executor2->Verifier2)
        self.assertEqual(res["goal_pipeline"]["iterations_used"], 1)
        self.assertEqual(res["goal_pipeline"]["total_agent_turns"], 4)
        self.assertIn("复核员审批通过方可实时生效", res["goal_pipeline"]["converged_final_report"])
        self.assertEqual(res["sop_engine"]["final_phase"], "completed")
        self.assertEqual(res["sop_engine"]["serialized_step_phases"], ["completed", "completed", "completed"])

    async def test_l4_fastapi_subapp_mount_and_unified_sse_gateway(self) -> None:
        res = await run_l4_exploration()
        self.assertEqual(res["pattern_4a_subapp_mount"]["esp_ready_status"], 200)
        self.assertEqual(res["pattern_4a_subapp_mount"]["esp_chat_status"], 200)
        self.assertEqual(res["pattern_4a_subapp_mount"]["esp_reply_kind"], "direct_qa")
        self.assertEqual(res["pattern_4b_unified_sse_facade"]["http_status"], 200)
        self.assertEqual(
            res["pattern_4b_unified_sse_facade"]["routed_backends"],
            ["finops_agent", "esp_agent"],
        )
        finals = res["pattern_4b_unified_sse_facade"]["final_messages_by_source"]
        self.assertIn("finops_agent", finals)
        self.assertIn("esp_agent", finals)

    async def test_l5_a2a_protocol_federation_and_type_boundary(self) -> None:
        res = await run_l5_exploration()
        self.assertEqual(res["discovered_agent_card"]["name"], "ESPAgentRemotePeer")
        self.assertEqual(res["direct_a2a_streaming"]["delta_chunks_count"], 2)
        self.assertIn("复核员审批通过方可实时生效", res["direct_a2a_streaming"]["reconstructed_answer"])
        self.assertTrue(len(res["pitfall_a2a_vs_team_member_boundary"]["caught_validation_error"]) > 0)
        self.assertIn("跨进程联邦协同完成", res["federated_hybrid_execution"]["final_reply"])

    async def test_l6_microkernel_lifecycle_isolation_and_hot_unload(self) -> None:
        res = await run_l6_exploration()
        order = res["topological_load_order"]
        self.assertLess(order.index("esp_knowledge_plugin"), order.index("finops_analytics_plugin"))
        self.assertLess(order.index("finops_analytics_plugin"), order.index("workorder_hitl_plugin"))
        self.assertLess(order.index("acgs_governance_plugin"), order.index("workorder_hitl_plugin"))

        self.assertTrue(res["namespace_collision_fix"]["both_query_records_preserved"])
        self.assertIn("skills_pack_plugin", res["capability_sandbox_guard"])
        self.assertEqual(res["synthesized_runtimes"]["sop_engine_phase"], "completed")

        hot = res["hot_unload_and_fencing"]
        self.assertIn("workorder_hitl_plugin", hot["reverse_dependency_protection"])
        self.assertEqual(hot["workorders_route_status_before_unload"], 200)
        self.assertEqual(hot["workorders_route_status_after_unload"], 404)
        self.assertTrue(hot["governance_route_status_unaffected"])
        self.assertIn("已卸载或失效", hot["stale_context_fence_error"])
        self.assertNotIn("workorder_executor", hot["remaining_subagents"])

    async def test_microkernel_cycle_and_strict_conflict_detection(self) -> None:
        # 1. 循环依赖环路检测
        m_a = PluginManifest(id="plugin_a", name="A", requires=("plugin_b",))
        m_b = PluginManifest(id="plugin_b", name="B", requires=("plugin_a",))
        with self.assertRaises(DependencyResolutionError):
            AgentPluginHost.topological_sort_manifests([m_a, m_b])

        # 2. 严格冲突模式 (`conflict_policy="error"`) 显式报错拦截
        strict_host = AgentPluginHost(conflict_policy="error")
        await strict_host.load_plugin(
            PluginManifest(id="p1", name="P1", capabilities=("tools",)),
            lambda ctx: ctx.register_tool(FunctionTool(lambda: "1", name="shared_tool")),
        )
        with self.assertRaises(PluginConflictError):
            await strict_host.load_plugin(
                PluginManifest(id="p2", name="P2", capabilities=("tools",)),
                lambda ctx: ctx.register_tool(FunctionTool(lambda: "2", name="shared_tool")),
            )


if __name__ == "__main__":
    unittest.main()
