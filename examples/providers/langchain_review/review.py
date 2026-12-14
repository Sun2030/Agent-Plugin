"""A real LangChain/LangGraph tool loop with an offline scripted model. No AgentScope imports."""

import json
from contextlib import asynccontextmanager

from langchain.agents import create_agent
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool


@tool
def check_limit(fixed: int, target: int, pool: int, days: int) -> str:
    """Return an indicative assessment. Approval is still required."""
    delta = target - fixed
    return json.dumps(
        {
            "delta": delta,
            "eligible": 0 < delta <= pool and 1 <= days <= 90,
            "requires_reviewer": True,
        }
    )


class ReviewModel(BaseChatModel):
    @property
    def _llm_type(self):
        return "offline-review"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        last = messages[-1]
        if isinstance(last, ToolMessage):
            reply = AIMessage(content=last.content)
        else:
            reply = AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "check_limit",
                        "args": json.loads(last.content),
                        "id": "review-1",
                    }
                ],
            )
        return ChatResult(generations=[ChatGeneration(message=reply)])


@asynccontextmanager
async def open_review():
    graph = create_agent(model=ReviewModel(), tools=[check_limit])

    async def review(payload, *, subject):
        # No checkpointer or shared chat history. Each request starts with one user message.
        state = await graph.ainvoke({"messages": [{"role": "user", "content": json.dumps(payload)}]})
        if not any(isinstance(m, ToolMessage) and m.name == "check_limit" for m in state["messages"]):
            raise RuntimeError("Expected a real LangChain tool execution")
        return json.loads(state["messages"][-1].content)

    yield review
