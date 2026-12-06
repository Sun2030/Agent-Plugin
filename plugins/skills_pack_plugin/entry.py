"""`skills_pack_plugin` 入口：通过 `LocalSkillLoader` 注册多源 `SKILL.md` 技能目录."""

from __future__ import annotations

from agent_plugin.microkernel import PluginContext


def register(ctx: PluginContext) -> None:
    ctx.register_skill_dir("skills", scan_subdir=True)
