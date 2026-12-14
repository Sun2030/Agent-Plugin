"""Single-event-loop admission and draining for host-created runtime snapshots."""

from __future__ import annotations

import asyncio
import inspect
from contextlib import ExitStack, aclosing, contextmanager
from typing import Any

from agentscope.agent import Agent
from agentscope.middleware import MiddlewareBase
from agentscope.pipeline import TeamPipeline
from agentscope.sop import SOPEngine
from agentscope.tool import ToolBase

from .errors import StalePluginContextError


class Generation:
    """No await between testing admission and accounting for a new reader."""

    def __init__(self, plugin_id: str, number: int):
        self.plugin_id = plugin_id
        self.number = number
        self.active = True
        self.readers = 0
        self.idle = asyncio.Event()
        self.idle.set()

    @contextmanager
    def use(self):
        if not self.active:
            raise StalePluginContextError(f"{self.plugin_id}@{self.number} 已卸载或失效，请重建运行时")
        self.readers += 1
        self.idle.clear()
        try:
            yield
        finally:
            self.readers -= 1
            if not self.readers:
                self.idle.set()


class Snapshot:
    def __init__(self, *generations: Generation):
        self.generations = generations

    @contextmanager
    def use(self):
        with ExitStack() as stack:
            for generation in self.generations:
                stack.enter_context(generation.use())
            yield


class ReplyGuard(MiddlewareBase):
    """Protect member entry points even when invoked separately from the parent."""

    def __init__(self, snapshot: Snapshot):
        self.snapshot = snapshot

    async def on_reply(self, agent, input_kwargs, next_handler):
        with self.snapshot.use():
            async with aclosing(next_handler(**input_kwargs)) as stream:
                async for event in stream:
                    yield event


class _StreamGuard:
    def __init__(self, snapshot: Snapshot, **kwargs: Any):
        self.snapshot = snapshot
        super().__init__(**kwargs)

    async def reply_stream(self, *args, **kwargs):
        with self.snapshot.use():
            async with aclosing(super().reply_stream(*args, **kwargs)) as stream:
                async for event in stream:
                    yield event


class ManagedAgent(_StreamGuard, Agent):
    async def reply(self, *args, **kwargs):
        with self.snapshot.use():
            return await super().reply(*args, **kwargs)


class ManagedTeam(_StreamGuard, TeamPipeline):
    pass


class ManagedSOP(_StreamGuard, SOPEngine):
    pass


class ManagedTool(ToolBase):
    """Keep native permission checks and tool middleware. Cover streaming consumption too."""

    def __init__(self, target: ToolBase, snapshot: Snapshot):
        super().__init__()
        self.target = target
        self.snapshot = snapshot
        for attr in (
            "name",
            "description",
            "input_schema",
            "is_read_only",
            "is_concurrency_safe",
            "is_external_tool",
            "is_state_injected",
            "metadata_schema",
            "is_mcp",
            "mcp_name",
        ):
            setattr(self, attr, getattr(target, attr))

    async def check_permissions(self, *args, **kwargs):
        with self.snapshot.use():
            return await self.target.check_permissions(*args, **kwargs)

    async def check_external_result(self, *args, **kwargs):
        with self.snapshot.use():
            return await self.target.check_external_result(*args, **kwargs)

    async def call(self, **kwargs):
        with self.snapshot.use():
            result = await self.target(**kwargs)
            if not inspect.isasyncgen(result):
                return result

        async def stream():
            with self.snapshot.use():
                async with aclosing(result):
                    async for item in result:
                        yield item

        return stream()
