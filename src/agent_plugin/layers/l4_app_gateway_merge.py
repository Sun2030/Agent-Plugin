"""【L4 应用与服务网关层合并】异构独立 Agent 应用在同一 FastAPI 网关下的双模式融合实证.

合并对象：
1. 现成仓库 `Sun2030/ESPAgent` 的完整 FastAPI 应用（`create_esp_app()`，自带幂等会话、双路检索、出站校验与自定义 SSE 帧协议）；
2. 自研 `FinOpsAnalyticsApp`（基于 AgentScope 2.0 `Agent.reply_stream()`，输出原生 `AgentEvent` 增量流）。

尝试并对比两种应用层合并范式：
- 模式 4A（反向路由挂载 `Sub-App Mount`）：`gateway.mount("/esp", esp_app)` + `gateway.mount("/finops", finops_app)`。
  优势：零代码入侵、独立 Lifespan 与路由空间；局限：前端仍感知两个不同入口与两套 SSE 数据格式。
- 模式 4B（统一对话门面与异构 SSE 帧桥接 `Unified Conversational Facade`）：
  暴露单一 `/gateway/chat/stream` 入口，网关层做轻量领域分流或联合编排，并将 `ESPAgent` 的整轮缓冲帧
  （`session_id`/`progress`/`message`/`end`）与 `FinOps` 的 AgentScope `TextBlockDeltaEvent` 统一归一化为标准网关事件流！
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncGenerator
from typing import Any

import httpx
from agentscope.event import TextBlockDeltaEvent
from agentscope.message import UserMsg
from esp_agent.domain.enums import TurnSource, UserRole
from esp_agent.domain.schemas import ChatRequest
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from agent_plugin.agents import build_billing_analytics_agent
from agent_plugin.integrations import build_standalone_esp_fastapi_app


class UnifiedGatewayRequest(BaseModel):
    """统一企业门面请求协议（屏蔽底层多个子 Agent 应用的参数差异）."""

    user_id: str = "admin_01"
    cornum: str = "CORP8801"
    query: str
    session_id: str | None = None


class UnifiedSSEEnvelope(BaseModel):
    """归一化后的网关 SSE 事件信封."""

    source_app: str = Field(description="实际承接子应用：esp_agent | finops_agent | gateway_router")
    event_type: str = Field(description="统一事件类型：route | progress | delta | final_message | done")
    payload: dict[str, Any]


def _format_sse(envelope: UnifiedSSEEnvelope) -> str:
    data = json.dumps(envelope.model_dump(mode="json"), ensure_ascii=False)
    return f"event: {envelope.event_type}\ndata: {data}\n\n"


def build_finops_fastapi_app() -> FastAPI:
    """构建独立运行的企业账单分析 AgentScope 2.0 子应用."""
    app = FastAPI(title="FinOps Billing Agent Service", version="0.1.0")

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "service": "finops_agent"}

    @app.post("/analyze")
    async def analyze(body: dict[str, str]) -> dict[str, str]:
        agent = build_billing_analytics_agent()
        msg = await agent.reply(UserMsg(name="user", content=body.get("query", "查询 CORP8801 张伟账单")))
        return {"agent": agent.name, "answer": msg.get_text_content()}

    return app


def build_unified_enterprise_gateway() -> FastAPI:
    """构建同时支持「模式 4A 子应用挂载」与「模式 4B 统一对话门面+异构流桥接」的企业级应用网关."""
    esp_app, esp_orchestrator = build_standalone_esp_fastapi_app()
    finops_app = build_finops_fastapi_app()

    gateway = FastAPI(title="Enterprise SuperAgent Gateway (L4 Merged App)", version="0.1.0")

    # --- 模式 4A：零侵入 ASGI 子应用挂载 ---
    gateway.mount("/esp", esp_app)
    gateway.mount("/finops", finops_app)

    # --- 模式 4B：统一意图分流 + 联合调用 + 异构 SSE 协议桥接门面 ---
    @gateway.post("/gateway/chat/stream")
    async def unified_chat_stream(req: UnifiedGatewayRequest) -> StreamingResponse:
        need_policy = any(k in req.query for k in ("怎么申请", "审批", "生效", "规则", "手册", "导出"))
        need_billing = any(k in req.query for k in ("账单", "消费", "已用", "授信池", "张伟", "李娜"))
        if not need_policy and not need_billing:
            need_policy = True

        async def _event_generator() -> AsyncGenerator[str, None]:
            routes = []
            if need_billing:
                routes.append("finops_agent")
            if need_policy:
                routes.append("esp_agent")
            yield _format_sse(
                UnifiedSSEEnvelope(
                    source_app="gateway_router",
                    event_type="route",
                    payload={"selected_backends": routes},
                )
            )

            # 1) 若涉及实时账单数据，先流式消费 FinOps AgentScope `TextBlockDeltaEvent`
            if need_billing:
                fin_agent = build_billing_analytics_agent()
                chunks: list[str] = []
                async for ev in fin_agent.reply_stream(UserMsg(name="user", content=req.query)):
                    if isinstance(ev, TextBlockDeltaEvent) and ev.delta:
                        chunks.append(ev.delta)
                        yield _format_sse(
                            UnifiedSSEEnvelope(
                                source_app="finops_agent",
                                event_type="delta",
                                payload={"text_delta": ev.delta},
                            )
                        )
                yield _format_sse(
                    UnifiedSSEEnvelope(
                        source_app="finops_agent",
                        event_type="final_message",
                        payload={"content": "".join(chunks)},
                    )
                )

            # 2) 若涉及制度与办理指引，桥接 ESPAgent `stream_turn` 的受控缓冲 SSE 帧
            if need_policy:
                esp_req = ChatRequest(
                    session_id=req.session_id,
                    client_request_id=f"gw_{uuid.uuid4().hex[:12]}",
                    user_id=req.user_id,
                    cornum=req.cornum,
                    user_role=UserRole.AUTHORIZER,
                    query="员工商务卡临时额度如何申请及何时生效？" if "临额" in req.query or "额度" in req.query else req.query,
                    source=TurnSource.USER_INPUT,
                )
                async for frame in esp_orchestrator.stream_turn(esp_req):
                    if frame.event == "progress":
                        yield _format_sse(
                            UnifiedSSEEnvelope(
                                source_app="esp_agent",
                                event_type="progress",
                                payload=frame.data,
                            )
                        )
                    elif frame.event == "message":
                        yield _format_sse(
                            UnifiedSSEEnvelope(
                                source_app="esp_agent",
                                event_type="final_message",
                                payload={
                                    "reply_kind": frame.data.get("reply_kind"),
                                    "content": frame.data.get("content"),
                                },
                            )
                        )

            yield _format_sse(
                UnifiedSSEEnvelope(
                    source_app="gateway_router",
                    event_type="done",
                    payload={"completed": True},
                )
            )

        return StreamingResponse(_event_generator(), media_type="text/event-stream")

    return gateway


async def run_l4_exploration() -> dict[str, Any]:
    gateway = build_unified_enterprise_gateway()
    transport = httpx.ASGITransport(app=gateway)

    async with httpx.AsyncClient(transport=transport, base_url="http://super-gateway.local") as client:
        # 1. 验证模式 4A：原封不动访问挂载在 `/esp` 下的现成仓库 ESPAgent 原生同步接口与健康检查
        esp_ready = await client.get("/esp/health/readiness")
        esp_sync = await client.post(
            "/esp/agent/chat",
            json={
                "client_request_id": "l4_req_001",
                "user_id": "u_admin_1",
                "cornum": "CORP8801",
                "user_role": "authorizer",
                "query": "员工商务卡临时额度如何申请及何时生效？",
                "source": "user_input",
            },
        )
        finops_sync = await client.post(
            "/finops/analyze",
            json={"query": "查询 CORP8801 张伟当月消费与可用池"},
        )

        # 2. 验证模式 4B：访问 `/gateway/chat/stream` 发起跨应用复合提问，消费归一化 SSE 流
        sse_resp = await client.post(
            "/gateway/chat/stream",
            json={
                "user_id": "u_admin_1",
                "cornum": "CORP8801",
                "query": "先查一下张伟这月账单，再告诉我怎么给他申请临时额度及何时审批生效？",
            },
        )
        raw_sse_lines = [line for line in sse_resp.text.splitlines() if line.startswith("data: ")]
        envelopes = [json.loads(line.removeprefix("data: ")) for line in raw_sse_lines]

    esp_body = esp_sync.json()
    return {
        "layer": "L4_Application_And_Gateway_Merge",
        "pattern_4a_subapp_mount": {
            "esp_ready_status": esp_ready.status_code,
            "esp_chat_status": esp_sync.status_code,
            "esp_reply_kind": esp_body.get("reply_kind"),
            "esp_answer_preview": esp_body.get("answer", "")[:80],
            "finops_chat_status": finops_sync.status_code,
            "finops_answer_preview": finops_sync.json().get("answer", "")[:80],
        },
        "pattern_4b_unified_sse_facade": {
            "http_status": sse_resp.status_code,
            "routed_backends": envelopes[0]["payload"]["selected_backends"],
            "total_normalized_events": len(envelopes),
            "event_types_seen": list(dict.fromkeys(e["event_type"] for e in envelopes)),
            "final_messages_by_source": {
                e["source_app"]: e["payload"]["content"][:80]
                for e in envelopes
                if e["event_type"] == "final_message"
            },
        },
    }
