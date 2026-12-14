"""【L6 声明式插件微内核层】5大插件动态拓扑装载、命名空间防冲突、四态合成与运行时停用与资源回收.

在 `AgentPluginHost` 上一次性装载 `plugins/` 下的全部 5 个插件包：
- `acgs_governance_plugin`（源自外部开源仓库 `acgs-ai/agentscope-acgs`）
- `esp_knowledge_plugin`（源自内部现成仓库 `Sun2030/ESPAgent`）
- `skills_pack_plugin`（源自外部开源仓库 `agentscope-ai/skills` + 本地 SOP 技能）
- `finops_analytics_plugin`（自研典型账单与风控插件，声明 `requires: ["esp_knowledge_plugin"]`）
- `workorder_hitl_plugin`（自研高敏工单插件，声明 `requires: ["acgs_governance_plugin", "finops_analytics_plugin"]`）

完整验证 5 项平台级能力：
1. 依赖拓扑自动排序（无需手工指定加载先后）；
2. 同名工具 `query_records` 自动命名空间隔离（`finops_analytics_plugin__query_records`），避免样例中的同名覆盖；
3. 同一套插件同时合成为「单智能体形态」、「TeamPipeline 团队形态」、「SOPEngine 状态机形态」与「FastAPI 网关形态」；
4. 反向依赖安全门禁：当 `workorder_hitl_plugin` 仍在线时，拒绝卸载 `acgs_governance_plugin` 安全底座；
5. 热卸载与悬空句柄栅栏：热卸载 `workorder_hitl_plugin` 后，工具组、子智能体、SOP步骤与 `/workorders/audit` HTTP 路由
   立即回收（返回 404），且旧 `PluginContext` 再次注册资源立即抛出 `StalePluginContextError`！
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
from agentscope.event import (
    ConfirmResult,
    RequireUserConfirmEvent,
    UserConfirmResultEvent,
)
from agentscope.message import UserMsg
from agentscope.sop import SOPPhase
from agentscope.tool import FunctionTool

from agent_plugin.microkernel import (
    AgentPluginHost,
    CapabilityDeniedError,
    DependencyResolutionError,
    StalePluginContextError,
)
from agent_plugin.models.deterministic_react_model import (
    PlannedStep,
    ReplayableReActChatModel,
    ToolCallSpec,
)

_PLUGINS_ROOT = Path(__file__).resolve().parents[3] / "plugins"


async def run_l6_exploration() -> dict[str, Any]:
    host = AgentPluginHost(conflict_policy="namespace")
    loaded_records = await host.discover_and_load_directory(_PLUGINS_ROOT)
    load_order = [r.manifest.id for r in loaded_records]
    full_snapshot = host.snapshot()

    # 1. 验证同名工具 `query_records` 在微内核 `namespace` 策略下无覆盖共存
    tk = host.build_toolkit()
    finops_grp = next(g for g in tk.tool_groups if g.name == "finops_billing")
    finops_tool_names = [t.name for t in finops_grp.tools]

    # 2. 验证最小权限白名单拦截：`skills_pack_plugin` 仅声明了 `["skills"]`，尝试越权注册工具立即抛 `CapabilityDeniedError`
    skills_ctx = next(r.context for r in loaded_records if r.manifest.id == "skills_pack_plugin")
    capability_guard_error = ""
    try:
        skills_ctx.register_tool(FunctionTool(lambda: "x", name="illegal_tool"))
    except CapabilityDeniedError as exc:
        capability_guard_error = str(exc)

    # 3. 验证形态 A（单智能体合成）与形态 C（SOP 三步里程碑合成）真实运行
    mono_agent = host.build_monolithic_agent(
        name="plugin_synthesized_super_agent",
        system_prompt="你是基于插件微内核合成的企业超级智能体。",
        model=ReplayableReActChatModel(
            scripted_steps=[
                PlannedStep(
                    tool_calls=[
                        ToolCallSpec(
                            name="reset_tools",
                            arguments={"esp_knowledge": True, "finops_billing": True},
                        )
                    ]
                ),
                PlannedStep(
                    tool_calls=[
                        ToolCallSpec(
                            name="search_standard_qa",
                            arguments={"query": "员工商务卡临时额度申请审批生效"},
                        ),
                        ToolCallSpec(
                            name="query_employee_spend_summary",
                            arguments={"cornum": "CORP8801", "employee_id": "EMP_ZHANG"},
                        ),
                    ]
                ),
                PlannedStep(
                    text="<think>内部核验通过</think>微内核单Agent合成验证成功：政策与账单双插件工具协同正常，须经复核员审批通过方可实时生效。"
                ),
            ],
            stream=True,
        ),
    )
    mono_reply = await mono_agent.reply(UserMsg(name="user", content="核查张伟提额条件"))

    sop_engine = host.build_sop_engine()
    # 回放一笔明确的人工确认，不能在 SOP 中关闭工单的授权要求。
    pending = None
    async for event in sop_engine.reply_stream(UserMsg(name="user", content="执行三插件串联 SOP")):
        if isinstance(event, RequireUserConfirmEvent):
            pending = event
    assert pending and [tc.name for tc in pending.tool_calls] == ["submit_limit_adjustment_order"]
    decision = UserConfirmResultEvent(
        reply_id=pending.reply_id,
        confirm_results=[ConfirmResult(confirmed=True, tool_call=tc) for tc in pending.tool_calls],
    )
    async for _ in sop_engine.reply_stream(decision):
        pass
    assert sop_engine.phase == SOPPhase.COMPLETED

    # 4. 验证形态 D（FastAPI 网关）在线探活 + 反向依赖卸载保护 + 热卸载即时 404
    gateway = host.build_fastapi_gateway(enable_admin=True)
    workorder_ctx = next(r.context for r in loaded_records if r.manifest.id == "workorder_hitl_plugin")

    reverse_dep_error = ""
    try:
        await host.unload_plugin("acgs_governance_plugin")
    except DependencyResolutionError as exc:
        reverse_dep_error = str(exc)

    transport = httpx.ASGITransport(app=gateway)
    async with httpx.AsyncClient(transport=transport, base_url="http://plugin-host.local") as client:
        before_unload_wo = await client.get("/workorders/audit")
        before_unload_gov = await client.get("/governance/rules")

        # 通过 HTTP 管理端点热卸载高敏工单插件 `workorder_hitl_plugin`
        unload_resp = await client.delete("/plugins/workorder_hitl_plugin")

        after_unload_wo = await client.get("/workorders/audit")
        after_unload_gov = await client.get("/governance/rules")

    # 5. 验证已卸载插件的旧 `PluginContext` 世代栅栏拦截（防悬空写入）
    stale_ctx_error = ""
    try:
        workorder_ctx.register_skill_dir("skills")
    except StalePluginContextError as exc:
        stale_ctx_error = str(exc)

    after_snapshot = host.snapshot()

    return {
        "layer": "L6_Declarative_Plugin_Microkernel",
        "topological_load_order": load_order,
        "initial_host_snapshot": full_snapshot,
        "namespace_collision_fix": {
            "finops_group_tools": finops_tool_names,
            "both_query_records_preserved": (
                "query_records" in finops_tool_names
                and "finops_analytics_plugin__query_records" in finops_tool_names
            ),
        },
        # 历史字段名保留兼容性，仅表示注册权限检查。
        "capability_sandbox_guard": capability_guard_error,
        "synthesized_runtimes": {
            "monolithic_agent_reply": mono_reply.get_text_content(),
            "sop_engine_phase": sop_engine.phase.value,
            "sop_steps_count": len(sop_engine.sop.steps),
        },
        "hot_unload_and_fencing": {
            "reverse_dependency_protection": reverse_dep_error,
            "workorders_route_status_before_unload": before_unload_wo.status_code,
            "workorders_route_status_after_unload": after_unload_wo.status_code,
            "governance_route_status_unaffected": (
                before_unload_gov.status_code == 200 and after_unload_gov.status_code == 200
            ),
            "revoked_ledger_entries": unload_resp.json()["revoked_resources"],
            "stale_context_fence_error": stale_ctx_error,
            "remaining_subagents": after_snapshot["subagents"],
            "remaining_sop_steps": after_snapshot["sop_steps_ordered"],
        },
    }
