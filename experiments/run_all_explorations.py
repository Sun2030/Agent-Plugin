#!/usr/bin/env python3
"""一键执行 L1~L6 全层次合并与插件化探索实验，并生成实证报告 `docs/evidence/exploration_evidence.json`."""

from __future__ import annotations

import asyncio
import json
import platform
import time
from pathlib import Path
from typing import Any

import agentscope

from agent_plugin.layers import (
    run_l1_exploration,
    run_l2_exploration,
    run_l3_exploration,
    run_l4_exploration,
    run_l5_exploration,
    run_l6_exploration,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]
_EVIDENCE_PATH = _REPO_ROOT / "docs" / "evidence" / "exploration_evidence.json"


async def run_all() -> dict[str, Any]:
    runners = [
        ("L1", run_l1_exploration),
        ("L2", run_l2_exploration),
        ("L3", run_l3_exploration),
        ("L4", run_l4_exploration),
        ("L5", run_l5_exploration),
        ("L6", run_l6_exploration),
    ]
    results: dict[str, Any] = {
        "environment": {
            "agentscope_version": agentscope.__version__,
            "python_version": platform.python_version(),
            "platform": platform.platform(),
            "integrated_repositories": [
                "Sun2030/ESPAgent (Enterprise Commercial Card Customer Service MVP on AgentScope 2.0)",
                "acgs-ai/agentscope-acgs (Constitutional Tool Governance Middleware on AgentScope 2.0)",
                "agentscope-ai/skills (Official AgentScope SKILL.md Packs)",
                "agentscope-ai/QwenPaw (Plugin Manifest & Revocable Ledger Design Reference)",
                "Sun2030/Agent-Plugin (3 Self-Built Archetype Agents + Stdio MCP Server + L6 Microkernel)",
            ],
        },
        "layers": {},
    }

    for code, fn in runners:
        t0 = time.perf_counter()
        out = await fn()
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
        out["execution_time_ms"] = elapsed_ms
        results["layers"][code] = out
        print(f"[PASS] {code} ({out['layer']}) completed in {elapsed_ms} ms")

    _EVIDENCE_PATH.parent.mkdir(parents=True, exist_ok=True)
    _EVIDENCE_PATH.write_text(
        json.dumps(results, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"\nEmpirical evidence saved to: {_EVIDENCE_PATH}")
    return results


if __name__ == "__main__":
    asyncio.run(run_all())
