"""Exercise the native and LangChain providers without ESPAgent, a key, or network services."""

import asyncio
import json
from pathlib import Path

from agent_plugin.microkernel import AgentPluginHost, Principal, StalePluginContextError

ROOT = Path(__file__).resolve().parents[1] / "examples" / "providers"
REQUEST = {"fixed": 20000, "target": 50000, "pool": 190000, "days": 30}


async def run():
    host = AgentPluginHost(allowed_plugins=frozenset({"python_rules", "langchain_review"}))
    user = Principal("demo", frozenset({"finance.read", "policy.read"}))
    records = await host.discover_and_load_directory(ROOT)

    def starts():
        return {r["id"]: r["provider_starts"] for r in host.snapshot()["active_plugins"]}

    try:
        bindings = [
            host.bind("finance.review", user, version=">=1,<2", plugin_id=r.manifest.id) for r in records
        ]
        report = {"catalog": host.catalog(user), "after_bind": starts()}
        results = {}
        for record, binding in zip(records, bindings, strict=True):
            answers = await asyncio.gather(*(binding.invoke(REQUEST) for _ in range(4)))
            assert all(a == {"delta": 30000, "eligible": True, "requires_reviewer": True} for a in answers)
            results[record.manifest.id] = answers[0]
        report.update(results=results, after_four_concurrent_calls_each=starts())
    finally:
        for record in reversed(records):
            await host.unload_plugin(record.manifest.id)
    try:
        await bindings[0].invoke(REQUEST)
    except StalePluginContextError:
        report["old_binding"] = "rejected"
    else:
        raise AssertionError("stale binding admitted")
    return report


if __name__ == "__main__":
    print(json.dumps(asyncio.run(run()), ensure_ascii=False, indent=2))
