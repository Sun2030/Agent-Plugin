"""Offline acceptance tests for discovery, execution policy and framework boundaries."""

import asyncio
import importlib.util
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from agentscope.message import UserMsg
from jsonschema import ValidationError

from agent_plugin.microkernel import (
    AgentPluginHost,
    CapabilityDeniedError,
    PluginConflictError,
    PluginManifest,
    Principal,
    StalePluginContextError,
)
from agent_plugin.models.deterministic_react_model import (
    PlannedStep,
    ReplayableReActChatModel,
    ToolCallSpec,
    collect_tool_results,
)

ROOT = Path(__file__).resolve().parents[1] / "examples" / "providers"
REQUEST = {"fixed": 20000, "target": 50000, "pool": 190000, "days": 30}
USER = Principal("alice", frozenset({"finance.read"}))
NATIVE = PluginManifest.from_json_file(ROOT / "python_rules/plugin.json")


class Capabilities(unittest.IsolatedAsyncioTestCase):
    async def test_catalog_permissions_version_and_explicit_choice(self):
        host = AgentPluginHost()
        await host.discover_and_load_directory(ROOT)
        self.assertEqual(host.catalog(Principal("guest", frozenset())), [])
        self.assertEqual([item["id"] for item in host.catalog(USER)], ["finance.review"] * 2)
        with self.assertRaises(PluginConflictError):
            host.bind("finance.review", USER)
        with self.assertRaises(CapabilityDeniedError):
            host.bind("finance.review", USER, version=">=2")
        with self.assertRaises(CapabilityDeniedError):
            host.bind("finance.explain", USER)
        self.assertTrue(
            all(not any(r["provider_starts"].values()) for r in host.snapshot()["active_plugins"])
        )

    async def test_manifest_selection_is_lazy_and_reuses_generation(self):
        host = AgentPluginHost()
        with self.assertRaises(PluginConflictError):
            await host.resolve(ROOT, "finance.review", USER)
        self.assertFalse(host.snapshot()["active_plugins"])
        selections = await asyncio.gather(
            *(host.resolve(ROOT, "finance.review", USER, plugin_id="python_rules") for _ in range(3))
        )
        active = host.snapshot()["active_plugins"]
        self.assertEqual([p["id"] for p in active], ["python_rules"])
        self.assertFalse(any(active[0]["provider_starts"].values()))
        for selected in selections:
            self.assertTrue((await selected.invoke(REQUEST))["eligible"])
        # Same version may not silently change from read to write.
        changed = NATIVE.provides[0].model_copy(update={"effect": "write"})
        with self.assertRaises(PluginConflictError):
            await host.load_plugin(
                NATIVE.model_copy(update={"provides": (changed,)}), plugin_dir=ROOT / "python_rules"
            )
        self.assertTrue((await selections[0].invoke(REQUEST))["eligible"])

    async def test_lazy_concurrent_calls_and_unload(self):
        host = AgentPluginHost()
        await host.discover_and_load_directory(ROOT, only_ids={"python_rules"})
        selected = host.bind("finance.review", USER, version=">=1,<2")
        toolkit = host.build_toolkit(bindings=(selected,), include_registered=False)
        self.assertEqual([t.name for t in toolkit.tool_groups[0].tools], ["finance_review"])
        with self.assertRaises(ValidationError):
            await selected.invoke(dict(REQUEST, subject="bob"))

        def starts():
            return host.snapshot()["active_plugins"][0]["provider_starts"]

        self.assertEqual(starts()["finance.review"], 0)
        results = await asyncio.gather(*(selected.invoke(dict(REQUEST, days=n)) for n in range(1, 101)))
        self.assertEqual(sum(r["eligible"] for r in results), 90)
        self.assertEqual(starts(), {"finance.review": 1, "finance.explain": 0})
        await host.unload_plugin("python_rules")
        with self.assertRaises(StalePluginContextError):
            await selected.invoke(REQUEST)
        with self.assertRaises(StalePluginContextError):
            await toolkit.tool_groups[0].tools[0](**REQUEST)

    async def test_write_default_deny_and_reauthorization(self):
        spec = NATIVE.provides[0].model_copy(update={"effect": "write", "permission": "finance.write"})
        manifest = NATIVE.model_copy(update={"provides": (spec,)})
        user = Principal("alice", frozenset({"finance.write"}))
        host = AgentPluginHost()
        await host.load_plugin(manifest, plugin_dir=ROOT / "python_rules")
        with self.assertRaises(CapabilityDeniedError):
            host.bind(spec.id, user)
        approvals = [("alice", "python_rules", 50000)]

        async def check(caller, pid, contract, request):
            key = caller.subject, pid, request["target"]
            if key in approvals:
                approvals.remove(key)
                return True
            return False

        host = AgentPluginHost(authorize=check)
        await host.load_plugin(manifest, plugin_dir=ROOT / "python_rules")
        binding = host.bind(spec.id, user)
        with self.assertRaises(CapabilityDeniedError):
            await binding.invoke(dict(REQUEST, target=55000))
        self.assertTrue((await binding.invoke(REQUEST))["eligible"])
        with self.assertRaises(CapabilityDeniedError):
            await binding.invoke(REQUEST)

    async def test_timeout_invalid_output_and_failed_prewarm(self):
        spec = NATIVE.provides[0].model_copy(update={"timeout_seconds": 0.1})
        manifest = NATIVE.model_copy(update={"provides": (spec,)})
        with TemporaryDirectory() as folder:
            root = Path(folder)
            file = root / "review.py"
            file.write_text("""from contextlib import asynccontextmanager
import asyncio
@asynccontextmanager
async def open_review():
    async def handle(payload, *, subject):
        if payload['days'] == 1:
            await asyncio.Event().wait()
        return {"eligible":True}
    yield handle
""")
            host = AgentPluginHost()
            await host.load_plugin(manifest, plugin_dir=root)
            binding = host.bind(spec.id, USER)
            file.write_text("raise RuntimeError('bad build')")
            with self.assertRaisesRegex(RuntimeError, "bad build"):
                await host.load_plugin(manifest, plugin_dir=root)
            with self.assertRaises(ValidationError):
                await binding.invoke(REQUEST)
            with self.assertRaises(TimeoutError):
                await binding.invoke(dict(REQUEST, days=1))
            await asyncio.wait_for(host.unload_plugin(manifest.id), 1)

    @unittest.skipUnless(importlib.util.find_spec("langchain"), "install the foreign extra")
    async def test_agentscope_to_langchain_round_trip(self):
        host = AgentPluginHost()
        await host.discover_and_load_directory(ROOT)
        graph = host.bind("finance.review", USER, plugin_id="langchain_review")
        python = host.bind("finance.review", USER, plugin_id="python_rules")

        def planner(messages, tools, choice, idx):
            if idx == 0:
                return PlannedStep(tool_calls=[ToolCallSpec(name="finance_review", arguments=REQUEST)])
            return PlannedStep(text=collect_tool_results(messages)[-1][2])

        agent = host.build_monolithic_agent(
            name="consumer",
            system_prompt="call review",
            model=ReplayableReActChatModel(planner=planner, stream=False),
            bindings=(graph,),
            include_registered=False,
        )
        reply = await agent.reply(UserMsg(name="user", content="试算"))
        self.assertIn("30000", reply.get_text_content())
        for change in ({}, {"days": 91}, {"pool": 29999}, {"target": 19000}):
            payload = dict(REQUEST, **change)
            self.assertEqual(await graph.invoke(payload), await python.invoke(payload))
        await host.unload_plugin("langchain_review")
        with self.assertRaises(StalePluginContextError):
            await agent.reply(UserMsg(name="user", content="再试算"))
