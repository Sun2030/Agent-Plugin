"""【L1 功能原子层合并】单 Agent 内多源 Tool / ToolGroup / Skill / MCP 组合与踩坑实证.

实证内容：
1. 实验 1A（Schema 经济学对比）：
   - 平铺全量合并（Flat Merge）：把 `ESPAgent` 知识工具 + 账单工具 + 风控工具 + 工单工具全部塞进 `basic` 组；
   - 渐进披露合并（Progressive Merge）：利用 AgentScope 2.0 的 `ToolGroup` + 内置元工具 `ResetTools` + `LocalSkillLoader` (`SkillViewer`)，
     首轮仅暴露元工具，按需激活目标业务组与技能文档。
2. 实验 1B（跨进程 Stdio MCP 挂载）：
   - 通过 `MCPClient(is_stateful=True, mcp_config=StdioMCPConfig(...))` 真实拉起 `mcp_servers/finops_billing_mcp_server.py` 子进程，
     验证跨进程工具在 `Toolkit` 中的零侵入融合调用。
3. 实验 1C（踩坑复现——原生 `Toolkit` 跨源同名工具静默覆盖）：
   - 复现两个模块同时提供 `query_records` 时，`Toolkit._get_available_tools` 静默后写覆盖先写的问题。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from agentscope.agent import Agent, InjectionConfig, ReActConfig
from agentscope.mcp import MCPClient, StdioMCPConfig
from agentscope.message import UserMsg
from agentscope.skill import LocalSkillLoader
from agentscope.tool import ToolGroup, Toolkit

from agent_plugin.agents import (
    build_billing_tools,
    build_risk_tools,
    build_workorder_tools,
)
from agent_plugin.integrations import build_esp_knowledge_toolkit_from_repo
from agent_plugin.models.deterministic_react_model import (
    PlannedStep,
    ReplayableReActChatModel,
    ToolCallSpec,
    collect_tool_results,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SKILLS_DIR = _REPO_ROOT / "plugins" / "skills_pack_plugin" / "skills"
_MCP_SERVER_SCRIPT = _REPO_ROOT / "mcp_servers" / "finops_billing_mcp_server.py"


async def run_l1_exploration() -> dict[str, Any]:
    # ------------------------------------------------------------------
    # 准备来自不同仓库/域的工具集合
    # ------------------------------------------------------------------
    esp_tk = build_esp_knowledge_toolkit_from_repo()
    esp_tools = list(esp_tk.tool_groups[0].tools)
    billing_tools = build_billing_tools()
    risk_tools = build_risk_tools()
    wo_tools = build_workorder_tools(require_human_confirm=False)

    # ------------------------------------------------------------------
    # 实验 1A-1：全量平铺合并（Flat Merge）
    # ------------------------------------------------------------------
    flat_model = ReplayableReActChatModel(
        model_name="l1-flat-model",
        scripted_steps=[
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
                text="【平铺合并答复】张伟当月已消费 ¥18,500（剩余授信池 ¥190,000），可由管理员在【额度管理】提交临额申请，经复核员审批后实时生效。"
            ),
        ],
        stream=False,
    )
    flat_agent = Agent(
        name="flat_merged_agent",
        system_prompt="你是企业综合助手。",
        model=flat_model,
        toolkit=Toolkit(tools=[*esp_tools, *billing_tools, *risk_tools, *wo_tools]),
        react_config=ReActConfig(max_iters=4),
        injection_config=InjectionConfig(inject_runtime_state=False),
    )
    flat_reply = await flat_agent.reply(
        UserMsg(name="user", content="查一下张伟这月账单，并告诉我怎么给他申请临时额度？")
    )
    flat_turn0_trace = flat_model.call_traces[0]

    # ------------------------------------------------------------------
    # 实验 1A-2：渐进式能力暴露（ToolGroup + ResetTools + SkillViewer）
    # ------------------------------------------------------------------
    def _progressive_planner(messages: list[Any], tools: list[dict] | None, _tc: Any, idx: int) -> PlannedStep:
        available = {t["function"]["name"] for t in (tools or []) if "function" in t}
        results = collect_tool_results(messages)
        if idx == 0:
            # 首轮仅暴露 ResetTools 与 view_skill：先查阅分诊技能并按需激活知识组与账单组（不激活高危工单组！）
            calls = []
            if "Skill" in available:
                calls.append(
                    ToolCallSpec(
                        name="Skill",
                        arguments={"skill_name": "card_finops_triage"},
                    )
                )
            if "reset_tools" in available:
                calls.append(
                    ToolCallSpec(
                        name="reset_tools",
                        arguments={"esp_knowledge": True, "finops_billing": True, "workorder_ops": False},
                    )
                )
            return PlannedStep(tool_calls=calls)
        if idx == 1:
            return PlannedStep(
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
            )
        return PlannedStep(
            text=(
                f"【渐进式合并答复（已执行 {len(results)} 项按需工具）】"
                "依据技能 `card_finops_triage` 与 `STD-QA-TEMP-LIMIT-001`：张伟逾期 ¥0，企业可用池 ¥190,000，"
                "管理员可在【额度管理->临时额度调整】提交，须经复核员审批通过方可实时生效。"
            )
        )

    prog_model = ReplayableReActChatModel(
        model_name="l1-progressive-model",
        planner=_progressive_planner,
        stream=False,
    )
    prog_toolkit = Toolkit(
        skills_or_loaders=[LocalSkillLoader(directory=str(_SKILLS_DIR), scan_subdir=True)],
        tool_groups=[
            ToolGroup(
                name="esp_knowledge",
                description="企服标准问答与操作手册双路检索组",
                tools=esp_tools,
            ),
            ToolGroup(
                name="finops_billing",
                description="企业账单流水与风控试算只读工具组",
                tools=[*billing_tools, *risk_tools],
            ),
            ToolGroup(
                name="workorder_ops",
                description="企服核心工单写操作工具组",
                tools=wo_tools,
            ),
        ],
    )
    prog_agent = Agent(
        name="progressive_merged_agent",
        system_prompt="你是企业综合助手，按需阅读技能并激活对应工具组。",
        model=prog_model,
        toolkit=prog_toolkit,
        react_config=ReActConfig(max_iters=5),
        injection_config=InjectionConfig(inject_runtime_state=False),
    )
    prog_reply = await prog_agent.reply(
        UserMsg(name="user", content="查一下张伟这月账单，并告诉我怎么给他申请临时额度？")
    )
    prog_turn0_trace = prog_model.call_traces[0]
    prog_turn1_trace = prog_model.call_traces[1]

    # ------------------------------------------------------------------
    # 实验 1B：真实跨进程 Stdio MCP Server 接入 Toolkit
    # ------------------------------------------------------------------
    mcp_client = MCPClient(
        name="finops_stdio_mcp",
        is_stateful=True,
        mcp_config=StdioMCPConfig(
            command=sys.executable,
            args=[str(_MCP_SERVER_SCRIPT)],
        ),
    )
    await mcp_client.connect()
    try:
        mcp_tools = await mcp_client.list_tools()
        mcp_tool_names = [t.name for t in mcp_tools]

        def _mcp_planner(messages: list[Any], tools: list[dict] | None, _tc: Any, idx: int) -> PlannedStep:
            available = [t["function"]["name"] for t in (tools or []) if "function" in t]
            ledger_tool = next(n for n in available if "mcp_query_corp_card_ledger" in n)
            sim_tool = next(n for n in available if "mcp_simulate_temp_limit_quota" in n)
            if idx == 0:
                return PlannedStep(
                    tool_calls=[
                        ToolCallSpec(
                            name=ledger_tool,
                            arguments={"cornum": "CORP8801", "employee_id": "EMP_ZHANG"},
                        ),
                        ToolCallSpec(
                            name=sim_tool,
                            arguments={
                                "cornum": "CORP8801",
                                "employee_id": "EMP_ZHANG",
                                "requested_temp_limit": 50000,
                                "valid_days": 30,
                            },
                        ),
                    ]
                )
            results = collect_tool_results(messages)
            return PlannedStep(text=f"MCP 跨进程联查成功：{results[-1][2]}")

        from agentscope.permission import PermissionMode

        mcp_agent = Agent(
            name="mcp_merged_agent",
            system_prompt="通过 MCP 服务核查企业账单与提额资格。",
            model=ReplayableReActChatModel(planner=_mcp_planner, stream=False),
            toolkit=Toolkit(tools=esp_tools, mcps=[mcp_client]),
            react_config=ReActConfig(max_iters=4),
            injection_config=InjectionConfig(inject_runtime_state=False),
        )
        # 实证发现：AgentScope 2.0 对外部 MCPTool 默认按零信任 ASK 拦截，受信任内网 MCP 需显式授权放行
        mcp_agent.state.permission_context.mode = PermissionMode.BYPASS
        mcp_reply = await mcp_agent.reply(
            UserMsg(name="user", content="用 MCP 核查 CORP8801 张伟提额到 50000 是否可行")
        )
    finally:
        await mcp_client.close()

    # ------------------------------------------------------------------
    # 实验 1C：复现原生 Toolkit 跨模块同名工具静默覆盖问题
    # ------------------------------------------------------------------
    collision_tk = Toolkit(
        tool_groups=[
            ToolGroup(
                name="billing_grp",
                description="账单组",
                tools=build_billing_tools(include_generic_collision_tool=True),
            ),
            ToolGroup(
                name="risk_grp",
                description="风控组",
                tools=build_risk_tools(include_generic_collision_tool=True),
            ),
        ]
    )
    resolved_tool = await collision_tk.get_tool("query_records")
    assert resolved_tool is not None
    # 调用被解析出的同名工具，观察到底是 billing_domain 还是被 risk_domain 静默覆盖
    from agentscope.message import ToolCallBlock
    from agentscope.state import AgentState

    st = AgentState()
    st.tool_context.activated_groups = ["billing_grp", "risk_grp"]
    last_resp_text = ""
    async for chunk in collision_tk.call_tool(
        ToolCallBlock(id="col_1", name="query_records", input=json.dumps({"key": "CORP8801"})),
        st,
    ):
        last_resp_text = "".join(b.text for b in chunk.content if hasattr(b, "text"))

    schema_saving_pct = round(
        (1.0 - prog_turn0_trace.tools_schema_bytes / max(1, flat_turn0_trace.tools_schema_bytes)) * 100,
        2,
    )

    return {
        "layer": "L1_Capability_Toolkit_Skill_MCP",
        "flat_merge": {
            "turn0_exposed_tools": flat_turn0_trace.exposed_tool_names,
            "turn0_schema_bytes": flat_turn0_trace.tools_schema_bytes,
            "reply_preview": flat_reply.get_text_content()[:80],
        },
        "progressive_merge": {
            "turn0_exposed_tools": prog_turn0_trace.exposed_tool_names,
            "turn0_schema_bytes": prog_turn0_trace.tools_schema_bytes,
            "turn1_activated_tools": prog_turn1_trace.exposed_tool_names,
            "turn1_schema_bytes": prog_turn1_trace.tools_schema_bytes,
            "turn0_schema_reduction_pct": schema_saving_pct,
            "workorder_tools_kept_isolated": "submit_limit_adjustment_order"
            not in prog_turn1_trace.exposed_tool_names,
            "reply_preview": prog_reply.get_text_content()[:90],
        },
        "stdio_mcp_merge": {
            "discovered_mcp_tools": mcp_tool_names,
            "mcp_reply": mcp_reply.get_text_content(),
        },
        "pitfall_silent_collision": {
            "duplicate_tool_name": "query_records",
            "registered_in_groups": ["billing_grp", "risk_grp"],
            "actual_winner_payload": json.loads(last_resp_text),
            "finding": "原生 Toolkit 在两个已激活 ToolGroup 含同名工具时后注册组静默覆盖先注册组，需微内核层引入命名空间策略治理。",
        },
    }
