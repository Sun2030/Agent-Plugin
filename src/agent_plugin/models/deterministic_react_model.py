"""基于真实 `agentscope.model.ChatModelBase` 的确定性可回放推理模型与真实网关工厂.

设计目标：
1. 100% 走通 AgentScope 2.0 真实内核链路（`Agent.reply_stream` -> `MiddlewareBase` 七大钩子 ->
   `Toolkit.call_tool` -> `PermissionEngine` -> `_StreamAccumulator` -> `GenerateStructuredOutput`）。
2. 当配置了 `AGENT_PLUGIN_LLM_API_KEY` 时可直接切换至 `OpenAIChatModel` 连接真实大模型网关；
   在离线 CI、架构对比评测与确定性复现实验下，使用 `ReplayableReActChatModel` 精确驱动多步工具调用、
   `<think>` 思维链分片流式吐字与结构化输出，并精确采集每次调用的暴露工具 Schema 体积与 Token 开销。
"""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field
from typing import Any

from agentscope.credential import CredentialBase, OpenAICredential
from agentscope.formatter import OpenAIChatFormatter
from agentscope.message import (
    Msg,
    TextBlock,
    ThinkingBlock,
    ToolCallBlock,
    ToolResultBlock,
)
from agentscope.model import (
    ChatModelBase,
    ChatResponse,
    ChatUsage,
    FinishedReason,
    OpenAIChatModel,
)
from agentscope.tool import ToolChoice
from pydantic import BaseModel


class LocalReplayCredential(CredentialBase):
    """本地确定性回放模型凭证."""


@dataclass(slots=True)
class ToolCallSpec:
    """单次工具调用规格."""

    name: str
    arguments: dict[str, Any]
    call_id: str = field(default_factory=lambda: f"call_{uuid.uuid4().hex[:10]}")


@dataclass(slots=True)
class PlannedStep:
    """单步模型响应计划（支持思考块、流式文本分片、并行工具调用）."""

    text: str = ""
    thinking: str = ""
    tool_calls: list[ToolCallSpec] = field(default_factory=list)
    stream_chunk_size: int = 12


@dataclass(slots=True)
class ModelCallTrace:
    """单次底层 `ChatModelBase._call_api` 真实入参快照（用于量化评测 Schema 开销与上下文隔离度）."""

    call_index: int
    model_name: str
    message_count: int
    exposed_tool_names: list[str]
    tools_schema_bytes: int
    messages_text_bytes: int
    estimated_input_tokens: int
    estimated_output_tokens: int
    tool_choice: Any


ReActStepPlanner = Callable[[list[Msg], list[dict] | None, ToolChoice | None, int], PlannedStep]


def extract_all_text(messages: list[Msg]) -> str:
    """提取消息列表中的全部可读文本与工具结果，便于策略规划器感知上下文."""
    parts: list[str] = []
    for m in messages:
        role = getattr(m, "role", m.name)
        content = getattr(m, "content", None)
        if isinstance(content, str):
            parts.append(f"[{role}] {content}")
        elif isinstance(content, list):
            for blk in content:
                if isinstance(blk, TextBlock):
                    parts.append(f"[{role}] {blk.text}")
                elif isinstance(blk, ToolResultBlock):
                    out_txt = "".join(
                        sub.text for sub in blk.output if isinstance(sub, TextBlock)
                    )
                    parts.append(f"[tool_result:{blk.name}:{blk.state}] {out_txt}")
    return "\n".join(parts)


def collect_tool_results(messages: list[Msg]) -> list[tuple[str, str, str]]:
    """从上下文消息历史中提取已执行的 `(tool_name, state, text_output)` 列表."""
    results: list[tuple[str, str, str]] = []
    for m in messages:
        content = getattr(m, "content", None)
        if isinstance(content, list):
            for blk in content:
                if isinstance(blk, ToolResultBlock):
                    txt = "".join(
                        sub.text for sub in blk.output if isinstance(sub, TextBlock)
                    )
                    state_str = blk.state.value if hasattr(blk.state, "value") else str(blk.state)
                    results.append((blk.name, state_str, txt))
    return results


class ReplayableReActChatModel(ChatModelBase):
    """继承自 AgentScope 2.0 `ChatModelBase` 的可观测确定性推理模型."""

    class Parameters(BaseModel):
        temperature: float = 0.0

    def __init__(
        self,
        model_name: str = "replay-qwen3-max",
        *,
        planner: ReActStepPlanner | None = None,
        scripted_steps: list[PlannedStep] | None = None,
        stream: bool = True,
        context_size: int = 32768,
    ) -> None:
        super().__init__(
            credential=LocalReplayCredential(name="local_replay"),
            model=model_name,
            parameters=self.Parameters(temperature=0.0),
            stream=stream,
            max_retries=1,
            context_size=context_size,
        )
        self.formatter = OpenAIChatFormatter()
        self._planner = planner
        self._scripted_steps = list(scripted_steps or [])
        self.call_traces: list[ModelCallTrace] = []
        self._call_counter = 0

    async def _call_api(
        self,
        model_name: str,
        messages: list[Msg],
        tools: list[dict] | None = None,
        tool_choice: ToolChoice | None = None,
        **kwargs: Any,
    ) -> ChatResponse | AsyncGenerator[ChatResponse, None]:
        t0 = time.perf_counter()
        idx = self._call_counter
        self._call_counter += 1

        exposed_names: list[str] = []
        for t in tools or []:
            fn = t.get("function") if isinstance(t, dict) else None
            if isinstance(fn, dict) and "name" in fn:
                exposed_names.append(str(fn["name"]))
            elif isinstance(t, dict) and "name" in t:
                exposed_names.append(str(t["name"]))

        tools_json = json.dumps(tools or [], ensure_ascii=False)
        msgs_text = extract_all_text(messages)
        tools_bytes = len(tools_json.encode("utf-8"))
        msgs_bytes = len(msgs_text.encode("utf-8"))
        in_tokens = max(1, (tools_bytes + msgs_bytes) // 3)

        if self._planner is not None:
            step = self._planner(messages, tools, tool_choice, idx)
        elif idx < len(self._scripted_steps):
            step = self._scripted_steps[idx]
        else:
            step = PlannedStep(text="已完成当前推理步骤。")

        tc_mode = getattr(tool_choice, "mode", None) or getattr(tool_choice, "value", None)
        tc_norm: Any = tc_mode if tc_mode is not None else (str(tool_choice) if tool_choice is not None else "auto")
        # 若上层（如 ReplyBudgetControlMiddleware）强制要求 `tool_choice == "none"`，尊重约束停止调工具
        if (tool_choice == "none" or tc_mode == "none") and step.tool_calls:
            step = PlannedStep(
                text=step.text or "已达到单轮 Token 预算上限，基于已有信息直接收敛总结输出。",
                thinking=step.thinking,
                tool_calls=[],
            )

        out_repr = step.text + step.thinking + "".join(
            json.dumps(tc.arguments, ensure_ascii=False) for tc in step.tool_calls
        )
        out_tokens = max(1, len(out_repr.encode("utf-8")) // 3)

        self.call_traces.append(
            ModelCallTrace(
                call_index=idx,
                model_name=model_name,
                message_count=len(messages),
                exposed_tool_names=exposed_names,
                tools_schema_bytes=tools_bytes,
                messages_text_bytes=msgs_bytes,
                estimated_input_tokens=in_tokens,
                estimated_output_tokens=out_tokens,
                tool_choice="none" if (tool_choice == "none" or tc_mode == "none") else tc_norm,
            )
        )

        usage = ChatUsage(
            input_tokens=in_tokens,
            output_tokens=out_tokens,
            time=round(max(0.001, time.perf_counter() - t0), 4),
        )

        final_blocks: list[TextBlock | ToolCallBlock | ThinkingBlock] = []
        if step.thinking:
            final_blocks.append(ThinkingBlock(thinking=step.thinking))
        if step.text:
            final_blocks.append(TextBlock(text=step.text))
        for tc in step.tool_calls:
            final_blocks.append(
                ToolCallBlock(
                    id=tc.call_id,
                    name=tc.name,
                    input=json.dumps(tc.arguments, ensure_ascii=False),
                )
            )

        if not self.stream:
            return ChatResponse(
                content=final_blocks,
                is_last=True,
                usage=usage,
                finished_reason=FinishedReason.COMPLETED,
            )

        async def _gen() -> AsyncGenerator[ChatResponse, None]:
            resp_id = f"resp_{uuid.uuid4().hex[:10]}"
            if step.thinking:
                yield ChatResponse(
                    id=resp_id,
                    content=[ThinkingBlock(thinking=step.thinking)],
                    is_last=False,
                )
            if step.text:
                txt_id = f"txt_{uuid.uuid4().hex[:8]}"
                chunk_sz = max(1, step.stream_chunk_size)
                for pos in range(0, len(step.text), chunk_sz):
                    piece = step.text[pos : pos + chunk_sz]
                    yield ChatResponse(
                        id=resp_id,
                        content=[TextBlock(id=txt_id, text=piece)],
                        is_last=False,
                    )
            for tc in step.tool_calls:
                yield ChatResponse(
                    id=resp_id,
                    content=[
                        ToolCallBlock(
                            id=tc.call_id,
                            name=tc.name,
                            input=json.dumps(tc.arguments, ensure_ascii=False),
                        )
                    ],
                    is_last=False,
                )
            yield ChatResponse(
                id=resp_id,
                content=final_blocks,
                is_last=True,
                usage=usage,
                finished_reason=FinishedReason.COMPLETED,
            )

        return _gen()


def build_chat_model(
    *,
    model_name: str = "qwen3-max",
    planner: ReActStepPlanner | None = None,
    scripted_steps: list[PlannedStep] | None = None,
    stream: bool = True,
) -> ChatModelBase:
    """统一模型构建入口：若配置了真实网关环境变量则走 `OpenAIChatModel`，否则走可回放模型."""
    api_key = os.getenv("AGENT_PLUGIN_LLM_API_KEY")
    base_url = os.getenv("AGENT_PLUGIN_LLM_BASE_URL")
    if api_key and base_url and planner is None and scripted_steps is None:
        return OpenAIChatModel(
            credential=OpenAICredential(api_key=api_key, base_url=base_url),
            model=os.getenv("AGENT_PLUGIN_LLM_MODEL", model_name),
            parameters=OpenAIChatModel.Parameters(temperature=0.1, parallel_tool_calls=True),
            stream=stream,
        )
    return ReplayableReActChatModel(
        model_name=model_name,
        planner=planner,
        scripted_steps=scripted_steps,
        stream=stream,
    )
