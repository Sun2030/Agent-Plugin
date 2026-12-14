import asyncio
import unittest
from pathlib import Path

import httpx
from agentscope.message import UserMsg
from agentscope.middleware import MiddlewareBase
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import FunctionTool, ToolGroup
from fastapi import APIRouter

from agent_plugin.agents import (
    WORKORDER_AUDIT_LOG,
    build_billing_analytics_agent,
    build_workorder_action_agent,
)
from agent_plugin.microkernel import (
    AgentPluginHost,
    CapabilityDeniedError,
    DependencyResolutionError,
    PluginConflictError,
    PluginManifest,
    StalePluginContextError,
    TeardownLedger,
)
from agent_plugin.models.deterministic_react_model import (
    PlannedStep,
    ReplayableReActChatModel,
    ToolCallSpec,
)

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
MANIFEST = PluginManifest(id="sample", name="Sample", capabilities=("tools", "http_routes"))
MSG = UserMsg(name="user", content="查询")


def register_version(version):
    def register(ctx):
        ctx.register_tool(FunctionTool(lambda: version, name="version"))
        router = APIRouter()

        @router.get("/version")
        async def current():
            return {"version": version}

        ctx.register_http_router(router, prefix="/sample")

    return register


class Lifecycle(unittest.IsolatedAsyncioTestCase):
    async def test_failed_candidate_not_visible_and_gateway_tracks_replacement(self):
        host = AgentPluginHost()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=host.build_fastapi_gateway()), base_url="http://test"
        ) as client:

            async def version():
                return (await client.get("/sample/version")).json()["version"]

            v1 = await host.load_plugin(MANIFEST, register_version("one"))
            old_tool = host.build_toolkit().tool_groups[0].tools[0]

            async def broken(ctx):
                register_version("broken")(ctx)
                self.assertEqual(await version(), "one")
                raise RuntimeError("bad version")

            with self.assertRaisesRegex(RuntimeError, "bad version"):
                await host.load_plugin(MANIFEST, broken)
            self.assertTrue(v1.active)
            self.assertEqual(await version(), "one")
            self.assertEqual((await client.delete("/plugins/sample")).status_code, 404)
            await host.load_plugin(MANIFEST, register_version("two"))
            self.assertEqual(await version(), "two")
            with self.assertRaises(StalePluginContextError):
                await old_tool()
            await host.unload_plugin("sample")
            self.assertEqual((await client.get("/sample/version")).status_code, 404)
            await host.load_plugin(MANIFEST, register_version("three"))
            self.assertEqual(await version(), "three")

    async def test_drain_blocks_new_calls_and_survives_cancelled_admin(self):
        admitted, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def slow():
            admitted.set()
            await release.wait()
            return "ok"

        host = AgentPluginHost()
        r = await host.load_plugin(MANIFEST, lambda c: c.register_tool(FunctionTool(slow)))
        r.ledger.record("resource", "test", closed.set)
        tool = host.build_toolkit().tool_groups[0].tools[0]
        request = asyncio.create_task(tool())
        await asyncio.wait_for(admitted.wait(), 2)
        removal = asyncio.create_task(host.unload_plugin("sample"))
        await asyncio.sleep(0)
        self.assertFalse(r.active)
        self.assertFalse(closed.is_set())
        self.assertFalse(removal.done())
        with self.assertRaises(StalePluginContextError):
            await tool()
        removal.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await removal
        release.set()
        await request
        await asyncio.wait_for(closed.wait(), 2)
        self.assertFalse(host.snapshot()["draining"])

    async def test_no_force_override_and_no_stale_compositions(self):
        host = AgentPluginHost()
        records = await host.discover_and_load_directory(PLUGINS, only_ids={"workorder_hitl_plugin"})
        self.assertEqual(len(records), 4)
        dep = next(r for r in records if r.manifest.id == "acgs_governance_plugin")
        with self.assertRaises(DependencyResolutionError):
            await host.unload_plugin(dep.manifest.id, force=True)
        with self.assertRaises(DependencyResolutionError):
            await host.load_plugin(dep.manifest, lambda c: None)
        team = host.build_team_pipeline(
            leader_name="leader",
            leader_prompt="test",
            leader_model=ReplayableReActChatModel(scripted_steps=[PlannedStep(text="done")]),
        )
        sop = host.build_sop_engine()
        await host.unload_plugin("workorder_hitl_plugin")
        for runtime in (team, sop):
            with self.assertRaises(StalePluginContextError):
                await anext(runtime.reply_stream(MSG))

    async def test_member_fresh_state_and_inherited_policy(self):
        observed = []

        class Audit(MiddlewareBase):
            async def on_reply(self, agent, input_kwargs, next_handler):
                observed.append(agent.name)
                async for event in next_handler(**input_kwargs):
                    yield event

        def register(ctx):
            ctx.register_middleware(Audit(), middleware_id="audit")
            ctx.register_subagent(
                lambda policies: build_billing_analytics_agent(name="billing", middlewares=policies),
                name="billing",
                description="查账",
            )

        host = AgentPluginHost()
        await host.load_plugin(
            PluginManifest(id="billing", name="Billing", capabilities=("middlewares", "subagents")), register
        )

        def team():
            return host.build_team_pipeline(
                leader_name="leader",
                leader_prompt="查账",
                leader_model=ReplayableReActChatModel(
                    scripted_steps=[
                        PlannedStep(
                            tool_calls=[
                                ToolCallSpec(
                                    name="TeamAssign", arguments={"member": "billing", "prompt": "查询张伟"}
                                )
                            ]
                        ),
                        PlannedStep(text="done"),
                    ],
                    stream=False,
                ),
            )

        first, second = team(), team()
        self.assertIsNot(first.members["billing"].agent.state, second.members["billing"].agent.state)
        async for _ in first.reply_stream(MSG):
            pass
        self.assertIn("leader", observed)
        self.assertIn("billing", observed)

    async def test_duplicate_groups_triple_collision_and_admission(self):
        host = AgentPluginHost(allowed_plugins=frozenset({"one", "two"}))
        with self.assertRaises(CapabilityDeniedError):
            await host.load_plugin(MANIFEST, lambda _: self.fail("unexpected execution"))

        def group(ctx):
            ctx.register_tool_group(
                ToolGroup(
                    name="lookup",
                    description="test",
                    tools=[FunctionTool(lambda: "result", name="query") for _ in range(3)],
                )
            )

        for name in ("one", "two"):
            manifest = PluginManifest(id=name, name=name, capabilities=("tool_groups",))
            if name == "one":
                await host.load_plugin(manifest, group)
            else:
                with self.assertRaises(PluginConflictError):
                    await host.load_plugin(manifest, group)
        names = [t.name for g in host.build_toolkit().tool_groups for t in g.tools]
        self.assertEqual(names, ["query", "one__query", "one__query_2"])

    async def test_cleanup_attempts_every_resource_once(self):
        ledger = TeardownLedger("test", 1)
        history = []

        def fail():
            history.append("bad")
            raise RuntimeError("cleanup")

        ledger.record("a", "first", lambda: history.append("first"))
        ledger.record("b", "bad", fail)
        with self.assertRaises(ExceptionGroup):
            await ledger.teardown_all()
        self.assertEqual(await ledger.teardown_all(), [])
        self.assertEqual(history, ["bad", "first"])

    async def test_publish_while_first_generation_is_busy(self):
        host = AgentPluginHost()
        started = asyncio.Event()
        release = asyncio.Event()
        history = []

        async def old():
            started.set()
            await release.wait()
            history.append("finished")
            return "one"

        def register(ctx):
            ctx.on_teardown("pool", lambda: history.append("closed"))
            ctx.register_tool(FunctionTool(old, name="version"))

        first = await host.load_plugin(MANIFEST, register)
        request = asyncio.create_task(host.build_toolkit().tool_groups[0].tools[0]())
        await asyncio.wait_for(started.wait(), 2)
        upgrading = asyncio.create_task(host.load_plugin(MANIFEST, register_version("two")))
        await asyncio.sleep(0)
        self.assertFalse(first.active)
        self.assertFalse(upgrading.done())
        response = await host.build_toolkit().tool_groups[0].tools[0]()
        self.assertIn("two", str(response))
        self.assertEqual(history, [])
        release.set()
        await asyncio.wait_for(asyncio.gather(request, upgrading), 2)
        self.assertEqual(history, ["finished", "closed"])

    async def test_member_permission_denial_prevents_write(self):
        checks = []

        class Forbid(MiddlewareBase):
            async def on_check_permission(self, agent, input_kwargs, next_handler):
                name = input_kwargs["tool_call"].name
                checks.append((agent.name, name))
                if name == "submit_limit_adjustment_order":
                    return PermissionDecision(behavior=PermissionBehavior.DENY, message="test policy")
                return await next_handler(**input_kwargs)

        def register(ctx):
            ctx.register_middleware(Forbid(), middleware_id="deny")
            ctx.register_subagent(
                lambda policies: build_workorder_action_agent(
                    name="orders", middlewares=policies, require_human_confirm=False
                ),
                name="orders",
                description="工单",
            )

        host = AgentPluginHost()
        await host.load_plugin(
            PluginManifest(id="orders", name="Orders", capabilities=("middlewares", "subagents")), register
        )
        team = host.build_team_pipeline(
            leader_name="leader",
            leader_prompt="提交",
            leader_model=ReplayableReActChatModel(
                scripted_steps=[
                    PlannedStep(
                        tool_calls=[
                            ToolCallSpec(name="TeamAssign", arguments={"member": "orders", "prompt": "提交"})
                        ]
                    ),
                    PlannedStep(text="done"),
                ],
                stream=False,
            ),
        )
        before = len(WORKORDER_AUDIT_LOG)
        async for _ in team.reply_stream(MSG):
            pass
        self.assertIn(("orders", "submit_limit_adjustment_order"), checks)
        self.assertEqual(len(WORKORDER_AUDIT_LOG), before)
