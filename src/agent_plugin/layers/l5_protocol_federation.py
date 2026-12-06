"""【L5 跨进程协议联邦层组合】基于 A2A 1.0 协议远端化 `ESPAgent` + 原生 `A2AAgent` 类型边界实证与适配.

实证内容：
1. 服务端封装：将现成仓库 `Sun2030/ESPAgent` 的 `CustomerServiceOrchestrator` 包装为符合 Google/Linux Foundation
   A2A 1.0 规范的独立 Starlette 服务（暴露 `/.well-known/agent-card.json` 与 JSON-RPC 流式 Artifact 接口）。
2. 客户端透明接入：使用 AgentScope 2.0 原生 `A2AAgent` 动态解析 `AgentCard` 并以本地 `TextBlockDeltaEvent` 流消费远端答复。
3. 源码级踩坑实证（`A2AAgent` 与进程内 `TeamPipeline` / `SOPEngine` 的类型契约边界）：
   - 发现 1：`A2AAgent` 刻意不继承 `agentscope.agent.Agent`（见 `_a2a_agent.py:192`），若直接塞入
     `TeamMember(agent=a2a_agent)` 会立即触发 Pydantic `ValidationError`；
   - 发现 2：`A2AAgent.reply_stream` 不接受 `structured_schema` 参数，不能直接充当 `SOPStep` 的 `executor`；
   - 解决方案：构建 `build_a2a_delegation_tool` 桥接器，把远端 `A2AAgent` 封装为标准 `FunctionTool`，
     从而让任意本地 Agent 或 `TeamPipeline` 总控无缝跨网协同远端异构 Agent！
"""

from __future__ import annotations

from typing import Annotated, Any

import httpx
from a2a.client import A2ACardResolver, ClientConfig, ClientFactory
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    Part,
    Task,
    TaskState,
    TaskStatus,
)
from a2a.utils.constants import TransportProtocol
from agentscope.agent import A2AAgent, Agent, InjectionConfig, ReActConfig
from agentscope.event import TextBlockDeltaEvent
from agentscope.message import UserMsg
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.pipeline import TeamMember
from agentscope.tool import FunctionTool, Toolkit
from esp_agent.domain.enums import TurnSource, UserRole
from esp_agent.domain.schemas import ChatRequest
from pydantic import Field, ValidationError
from starlette.applications import Starlette

from agent_plugin.agents import build_billing_tools
from agent_plugin.integrations import build_standalone_esp_fastapi_app
from agent_plugin.models.deterministic_react_model import (
    PlannedStep,
    ReplayableReActChatModel,
    ToolCallSpec,
    collect_tool_results,
)


class ESPAgentA2AExecutor(AgentExecutor):
    """将 `ESPAgent` 主链路编排器桥接为标准 A2A 1.0 `AgentExecutor`."""

    def __init__(self) -> None:
        _, self._orchestrator = build_standalone_esp_fastapi_app()

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        if context.task_id is None or context.context_id is None:
            raise RuntimeError("Missing A2A task_id or context_id")

        await event_queue.enqueue_event(
            Task(
                id=context.task_id,
                context_id=context.context_id,
                status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
            )
        )
        updater = TaskUpdater(event_queue, task_id=context.task_id, context_id=context.context_id)
        await updater.start_work()

        req = ChatRequest(
            session_id=f"a2a_{context.context_id[:24]}",
            client_request_id=f"a2a_task_{context.task_id[:24]}",
            user_id="a2a_federated_caller",
            cornum="CORP8801",
            user_role=UserRole.AUTHORIZER,
            query=context.get_user_input() or "员工商务卡临时额度如何申请及何时生效？",
            source=TurnSource.USER_INPUT,
        )

        final_text = ""
        async for frame in self._orchestrator.stream_turn(req):
            if frame.event == "message":
                final_text = str(frame.data.get("content") or "")

        artifact_id = f"{context.task_id}-esp-answer"
        # 分两片推送 Artifact Chunk，验证客户端 A2AAgent 的流式增量聚合能力
        mid = max(1, len(final_text) // 2)
        await updater.add_artifact(
            [Part(text=final_text[:mid])],
            artifact_id=artifact_id,
            append=False,
            last_chunk=False,
        )
        await updater.add_artifact(
            [Part(text=final_text[mid:])],
            artifact_id=artifact_id,
            append=True,
            last_chunk=True,
        )
        await updater.complete()

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        if context.task_id and context.context_id:
            await TaskUpdater(
                event_queue, task_id=context.task_id, context_id=context.context_id
            ).cancel()


def build_esp_a2a_starlette_app(base_url: str = "http://esp-a2a.remote") -> Starlette:
    """构建暴露 `ESPAgent` 能力的 A2A 1.0 标准服务端应用."""
    card = AgentCard(
        name="ESPAgentRemotePeer",
        description="商务卡企业服务平台权威制度与操作指引远端智能体（A2A 1.0 联邦节点）",
        version="1.0.0",
        supported_interfaces=[
            AgentInterface(
                url=base_url,
                protocol_binding="JSONRPC",
                protocol_version="1.0",
            )
        ],
        capabilities=AgentCapabilities(streaming=True),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[
            AgentSkill(
                id="commercial_card_policy_qa",
                name="商务卡企服制度权威问答",
                description="解答临时额度调整、审批生效前提与账单导出政策。",
                tags=["policy", "commercial-card", "esp"],
            )
        ],
    )
    handler = DefaultRequestHandler(
        agent_executor=ESPAgentA2AExecutor(),
        task_store=InMemoryTaskStore(),
        agent_card=card,
    )
    return Starlette(
        routes=[
            *create_agent_card_routes(card),
            *create_jsonrpc_routes(handler, rpc_url="/"),
        ]
    )


def build_a2a_delegation_tool(
    card: AgentCard,
    httpx_client: httpx.AsyncClient,
    *,
    tool_name: str = "consult_remote_esp_a2a_agent",
) -> FunctionTool:
    """跨协议适配器：将远端 `A2AAgent` 包装为标准 `FunctionTool`，消除 `TeamMember` 名义类型壁垒."""

    async def _call_remote_a2a(
        question: Annotated[str, Field(description="发往远端 ESPAgent A2A 节点的完整业务制度咨询问题")],
    ) -> str:
        """通过 A2A 1.0 JSON-RPC 流式协议远程咨询 ESPAgent 权威客服节点。"""
        sdk_client = ClientFactory(
            ClientConfig(
                streaming=True,
                polling=False,
                httpx_client=httpx_client,
                supported_protocol_bindings=[TransportProtocol.JSONRPC],
            )
        ).create(card)
        remote_agent = A2AAgent(card, client=sdk_client)
        msg = await remote_agent.reply(UserMsg(name="federated_coordinator", content=question))
        return msg.get_text_content()

    return FunctionTool(
        _call_remote_a2a,
        name=tool_name,
        is_concurrency_safe=True,
        is_read_only=True,
        permission=PermissionDecision(
            behavior=PermissionBehavior.ALLOW,
            message="远端只读 A2A 咨询节点自动放行",
        ),
    )


async def run_l5_exploration() -> dict[str, Any]:
    base_url = "http://esp-a2a.remote"
    a2a_app = build_esp_a2a_starlette_app(base_url=base_url)
    transport = httpx.ASGITransport(app=a2a_app)

    async with httpx.AsyncClient(transport=transport, base_url=base_url) as http_client:
        # 1. 标准 A2A 服务发现：拉取 `/.well-known/agent-card.json`
        card = await A2ACardResolver(httpx_client=http_client, base_url=base_url).get_agent_card()

        # 2. 直接通过 AgentScope 2.0 `A2AAgent` 流式消费远端 `ESPAgent`
        sdk_client = ClientFactory(
            ClientConfig(
                streaming=True,
                polling=False,
                httpx_client=http_client,
                supported_protocol_bindings=[TransportProtocol.JSONRPC],
            )
        ).create(card)

        streamed_deltas: list[str] = []
        direct_a2a_agent = A2AAgent(card, client=sdk_client)
        async for ev in direct_a2a_agent.reply_stream(
            UserMsg(name="user", content="员工商务卡临时额度如何申请及何时生效？")
        ):
            if isinstance(ev, TextBlockDeltaEvent) and ev.delta:
                streamed_deltas.append(ev.delta)

        # 3. 实证复现源码边界：尝试把 `A2AAgent` 直接塞进 `TeamMember`
        type_boundary_error = ""
        try:
            TeamMember(agent=direct_a2a_agent, description="远端客服")  # type: ignore[arg-type]
        except ValidationError as exc:
            type_boundary_error = exc.errors()[0]["msg"]

        # 4. 使用 `build_a2a_delegation_tool` 适配器，实现本地账单工具 + 远端 A2A 节点的跨协议联邦协同！
        a2a_tool = build_a2a_delegation_tool(card, http_client)

        def _fed_planner(messages: list[Any], _tools: Any, _tc: Any, idx: int) -> PlannedStep:
            results = collect_tool_results(messages)
            if idx == 0:
                return PlannedStep(
                    tool_calls=[
                        ToolCallSpec(
                            name="query_employee_spend_summary",
                            arguments={"cornum": "CORP8801", "employee_id": "EMP_ZHANG"},
                        ),
                        ToolCallSpec(
                            name="consult_remote_esp_a2a_agent",
                            arguments={"question": "员工商务卡临时额度如何申请及何时生效？"},
                        ),
                    ]
                )
            return PlannedStep(
                text=(
                    f"【跨进程联邦协同完成】本地账单核查与远端 A2A 节点（`{card.name}`）并发返回：\n"
                    f"- 本地账单：{results[0][2][:70]}...\n"
                    f"- 远端制度：{results[1][2]}"
                )
            )

        federated_coordinator = Agent(
            name="federated_coordinator",
            system_prompt="融合本地账单库与远端 A2A 制度节点回答客户问题。",
            model=ReplayableReActChatModel(planner=_fed_planner, stream=False),
            toolkit=Toolkit(tools=[*build_billing_tools(), a2a_tool]),
            react_config=ReActConfig(max_iters=4),
            injection_config=InjectionConfig(inject_runtime_state=False),
        )
        fed_reply = await federated_coordinator.reply(
            UserMsg(name="user", content="联查张伟本地账单与远端企服临时额度政策")
        )

    return {
        "layer": "L5_Protocol_Federation_A2A_And_MCP",
        "discovered_agent_card": {
            "name": card.name,
            "skills": [s.id for s in card.skills],
            "protocol_binding": card.supported_interfaces[0].protocol_binding,
            "protocol_version": card.supported_interfaces[0].protocol_version,
        },
        "direct_a2a_streaming": {
            "delta_chunks_count": len(streamed_deltas),
            "reconstructed_answer": "".join(streamed_deltas),
        },
        "pitfall_a2a_vs_team_member_boundary": {
            "attempted": "TeamMember(agent=A2AAgent(...))",
            "caught_validation_error": type_boundary_error,
            "root_cause": "A2AAgent 刻意不继承 Agent 且无本地 AgentState/structured_schema，需经 DelegationTool 桥接。",
        },
        "federated_hybrid_execution": {
            "final_reply": fed_reply.get_text_content(),
        },
    }
