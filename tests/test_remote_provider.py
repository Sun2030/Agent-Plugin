"""A data-only host delegates to a separately started LangChain worker."""

import asyncio
import importlib.util
import os
import sys
import unittest
from pathlib import Path

import httpx

from agent_plugin.microkernel import (
    AgentPluginHost,
    CapabilityDeniedError,
    PluginManifest,
    Principal,
    RemoteEndpoint,
    StalePluginContextError,
)

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
REQUEST = {"fixed": 20000, "target": 50000, "pool": 30000, "days": 30}
USER = Principal("alice", frozenset({"finance.read"}))


class Remote(unittest.IsolatedAsyncioTestCase):
    async def test_no_local_entry_and_no_unapproved_endpoint(self):
        host = AgentPluginHost(allow_local_code=False)
        with self.assertRaises(CapabilityDeniedError):
            await host.discover_and_load_directory(EXAMPLES / "providers")
        with self.assertRaises(CapabilityDeniedError):
            await host.load_plugin(
                PluginManifest(id="test", name="test", entry=None),
                lambda _: self.fail("must reject before calling"),
            )
        with self.assertRaises(CapabilityDeniedError):
            await host.discover_and_load_directory(EXAMPLES / "remote")
        self.assertFalse(host.snapshot()["active_plugins"])

    @unittest.skipUnless(importlib.util.find_spec("langchain"), "install the foreign extra")
    async def test_separate_worker_over_loopback(self):
        worker = await asyncio.create_subprocess_exec(
            sys.executable,
            str(EXAMPLES / "providers/langchain_review/server.py"),
            stdout=asyncio.subprocess.PIPE,
        )
        try:
            async with asyncio.timeout(40):
                port = int(await worker.stdout.readline())
                base = f"http://127.0.0.1:{port}"
                async with httpx.AsyncClient(base_url=base) as client:
                    while True:
                        try:
                            response = await client.get("/ready")
                            break
                        except httpx.ConnectError:
                            if worker.returncode is not None:
                                self.fail("worker exited during startup")
                            await asyncio.sleep(0.05)
                    self.assertEqual(response.json()["pid"], worker.pid)
                    self.assertNotEqual(worker.pid, os.getpid())
                # Derive approval from an independent host-side reference, never from
                # the manifest presented by the remote provider.
                approved = PluginManifest.from_json_file(
                    EXAMPLES / "providers/python_rules/plugin.json"
                ).provides[0]
                contract = approved.model_copy(update={"factory": None})
                host = AgentPluginHost(
                    allow_local_code=False,
                    remote_endpoints={
                        ("remote_review", contract.id): RemoteEndpoint(contract, base + "/review")
                    },
                )
                binding = await host.resolve(EXAMPLES / "remote", "finance.review", USER, version="~=1.0")
                self.assertEqual(
                    await binding.invoke(REQUEST),
                    {"delta": 30000, "eligible": True, "requires_reviewer": True},
                )
                self.assertFalse((await binding.invoke(dict(REQUEST, pool=29999)))["eligible"])
                await host.unload_plugin("remote_review")
                with self.assertRaises(StalePluginContextError):
                    await binding.invoke(REQUEST)
        finally:
            if worker.returncode is None:
                worker.terminate()
                try:
                    await asyncio.wait_for(worker.wait(), 5)
                except TimeoutError:
                    worker.kill()
                    await worker.wait()
