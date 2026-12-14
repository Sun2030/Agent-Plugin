"""可撤销资源登记账本 (`TeardownLedger`)，逆序尝试释放每一项资源."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

CleanupCallback = Callable[[], None | Awaitable[None]]


@dataclass
class Registration:
    """单项插件贡献的可撤销句柄."""

    plugin_id: str
    generation: int
    kind: str
    resource_id: str
    _release_fn: CleanupCallback
    _released: bool = field(default=False, init=False)

    async def revoke(self) -> None:
        """幂等撤销该项注册贡献."""
        if self._released:
            return
        self._released = True
        res = self._release_fn()
        if inspect.isawaitable(res):
            await res


class TeardownLedger:
    """按后进先出（LIFO）顺序维护单个插件世代所持有的全部宿主注册项."""

    def __init__(self, plugin_id: str, generation: int) -> None:
        self.plugin_id = plugin_id
        self.generation = generation
        self._entries: list[Registration] = []

    @property
    def entries(self) -> tuple[Registration, ...]:
        return tuple(self._entries)

    def record(self, kind: str, resource_id: str, release_fn: CleanupCallback) -> Registration:
        reg = Registration(
            plugin_id=self.plugin_id,
            generation=self.generation,
            kind=kind,
            resource_id=resource_id,
            _release_fn=release_fn,
        )
        self._entries.append(reg)
        return reg

    async def teardown_all(self) -> list[str]:
        """按注册逆序（LIFO）全量撤销并清空，返回已回收资源标识列表."""
        revoked_ids: list[str] = []
        failures = []
        for reg in reversed(self._entries):
            if not reg._released:
                try:
                    await reg.revoke()
                except Exception as exc:  # noqa: BLE001 - aggregate after attempting every release
                    exc.add_note(f"{reg.plugin_id}@{reg.generation}:{reg.resource_id}")
                    failures.append(exc)
                    continue
                revoked_ids.append(f"{reg.kind}:{reg.resource_id}")
        self._entries.clear()
        if failures:
            raise ExceptionGroup("部分资源释放失败", failures)
        return revoked_ids
