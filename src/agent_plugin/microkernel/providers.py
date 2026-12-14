"""Trusted, lazy JSON providers. Provider modules need no import from the host framework."""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
from agentscope.tool import FunctionTool
from jsonschema import Draft202012Validator

from .errors import CapabilityDeniedError, PluginError
from .lifetime import Generation
from .manifest import CapabilitySpec

Payload = dict[str, Any]


@dataclass(frozen=True)
class Principal:
    """Provided by the authentication layer, never derived from the model's tool arguments."""

    subject: str
    grants: frozenset[str]


Authorize = Callable[[Principal, str, CapabilitySpec, Payload], Awaitable[bool]]


def prepare_entry(directory: Path, entry: str) -> Callable:
    """Capture source at staging. No module execution until the returned loader runs."""
    name, _, fn = entry.partition(":")
    file = (directory / f"{name}.py").resolve()
    if file.parent != directory.resolve() or not file.is_file():
        raise PluginError(f"插件入口不可用: {file}")
    code = compile(file.read_bytes(), str(file), "exec")

    def load():
        module = ModuleType(f"_plugin_{directory.name}_{name}")
        module.__file__ = str(file)
        exec(code, module.__dict__)  # noqa: S102 - trusted plugin source captured at staging
        target = getattr(module, fn or "register", None)
        if not callable(target):
            raise PluginError(f"插件入口不可调用: {entry}")
        return target

    return load


@dataclass(frozen=True)
class RemoteEndpoint:
    """Host-owned exact contract and URL. Neither comes from an agent tool argument."""

    contract: CapabilitySpec
    url: str

    @asynccontextmanager
    async def open(self):
        async with httpx.AsyncClient(follow_redirects=False, timeout=self.contract.timeout_seconds) as client:

            async def invoke(payload, *, subject):
                response = await client.post(self.url, json={"subject": subject, "payload": payload})
                response.raise_for_status()
                return response.json()

            yield invoke


class Provider:
    """One stateless/reentrant handler per (plugin generation, capability)."""

    def __init__(self, spec: CapabilitySpec, generation: Generation, loader: Callable):
        self.spec = spec.model_copy(deep=True)
        self.generation = generation
        self._load = loader
        self.inputs = Draft202012Validator(self.spec.input_schema)
        self.outputs = Draft202012Validator(self.spec.output_schema)
        self._lock = asyncio.Lock()
        self._stack = AsyncExitStack()
        self._handler = None
        self.starts = 0

    async def start(self):
        async with self._lock:
            if self._handler is None:
                async with AsyncExitStack() as staging:
                    handler = await staging.enter_async_context(self._load()())
                    if not callable(handler) or not (
                        inspect.iscoroutinefunction(handler) or inspect.iscoroutinefunction(handler.__call__)
                    ):
                        raise PluginError("工厂必须提供可调用的异步处理器")
                    self._stack = staging.pop_all()
                    self._handler = handler
                    self.starts += 1
            return self._handler

    async def close(self):
        self._handler = None
        await self._stack.aclose()


@dataclass(frozen=True)
class Binding:
    """Pinned to a generation and a caller. No implicit failover for side effects."""

    _provider: Provider
    _principal: Principal
    _authorize: Authorize | None

    async def invoke(self, payload: Payload) -> Payload:
        provider = self._provider
        spec = provider.spec
        with provider.generation.use():
            async with asyncio.timeout(spec.timeout_seconds):
                request = json.loads(json.dumps(payload, allow_nan=False))
                provider.inputs.validate(request)
                allowed = spec.permission in self._principal.grants
                if allowed and self._authorize:
                    allowed = (
                        await self._authorize(
                            self._principal,
                            provider.generation.plugin_id,
                            spec.model_copy(deep=True),
                            deepcopy(request),
                        )
                        is True
                    )
                elif spec.effect == "write":
                    allowed = False
                if not allowed:
                    raise CapabilityDeniedError(f"执行被拒绝: {spec.id}")
                handler = await provider.start()
                result = await handler(request, subject=self._principal.subject)
                response = json.loads(json.dumps(result, allow_nan=False))
                provider.outputs.validate(response)
                return response

    def as_tool(self) -> FunctionTool:
        spec = self._provider.spec

        async def execute(**kwargs):
            return json.dumps(await self.invoke(kwargs), ensure_ascii=False)

        return FunctionTool(
            execute,
            name=spec.id.replace(".", "_"),
            description=spec.description,
            input_schema=deepcopy(spec.input_schema),
            is_read_only=spec.effect == "read",
            is_concurrency_safe=spec.effect == "read",
        )
