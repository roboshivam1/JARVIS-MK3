# =============================================================================
# src/jarvis/jobs/hud.py - hud.api: a HUD scene drawn through the API
# =============================================================================
#
# The fallback for hud.cc. When the owner's Claude plan cannot draw a
# scene (out of usage, past the budget, the runner offline mid-job), the
# Core draws it itself with the same brief and the same four abilities
# the runner has: read the HUD language, peek at a view, show a scene,
# save it under a name. Runs on the Core (requires:[]).
# =============================================================================

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from jarvis.agentloop.loop import run_agent_loop
from jarvis.agentloop.toolset import InlineTool, Toolset
from jarvis.core.hud.service import HudService
from jarvis.core.queue.registry import JobContext, JobTypeRegistry, JobTypeSpec
from jarvis.jobs.claude_code import HUD_API, HudCcOut
from jarvis.llm.layer import LLMLayer
from jarvis.llm.tiers import Tier

DESIGNER = "subagent.designer"

DESIGNER_PROMPT = """\
You draw one scene on the owner's HUD - a screen beside his assistant,
JARVIS - from JARVIS's brief. Fill blocks from the owner's records with
"data" references (peek at a view first if you need its numbers to decide).
Clear, few blocks, the point first. Show it once with hud_show; fix and
retry if it is refused. If it is a scene he will want again (a weekly
review, a standing dashboard), hud_save it under a short name. Finish with
one line saying what you showed."""


class HudApiIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    brief: str = Field(min_length=1)
    words: str = ""
    replace: str | None = None


class _Show(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=80)
    blocks: list[dict[str, Any]] = Field(min_length=1, max_length=8)
    layout: Literal["stack", "grid"] = "stack"
    replace: str | None = None


class _Peek(BaseModel):
    model_config = ConfigDict(extra="forbid")
    view: dict[str, Any] = Field(description='{"view": "<name>", ...params}')


class _Save(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=60)
    scene: str = Field(min_length=1, max_length=40)


def designer_brief(brief: str, words: str, replace: str | None) -> str:
    parts = [f"JARVIS's brief: {brief}"]
    if words:
        parts.append(f"The owner said: {words}")
    if replace:
        parts.append(f"Replace scene {replace} (pass replace={replace}).")
    return "\n".join(parts)


def register_hud_jobs(registry: JobTypeRegistry, llm: LLMLayer, hud: HudService) -> None:
    async def handle(payload: BaseModel, ctx: JobContext) -> BaseModel:
        assert isinstance(payload, HudApiIn)
        shown: list[str] = []

        async def hud_show(args: _Show) -> str:
            said = await hud.show(args.title, args.blocks, layout=args.layout,
                                  replace=args.replace or payload.replace)
            found = re.search(r" as (\S+) \"", said)
            if found:
                shown.append(found.group(1))
            return said

        async def hud_peek(args: _Peek) -> str:
            return await hud.peek(args.view)

        async def hud_save(args: _Save) -> str:
            return await hud.save_as(args.name, args.scene)

        tools = Toolset()
        for name, description, model, handler in (
            ("hud_show", "Show the scene on the HUD.", _Show, hud_show),
            ("hud_peek", "A view's numbers, to decide what to show.", _Peek, hud_peek),
            ("hud_save", "Keep a shown scene under a short name.", _Save, hud_save),
        ):
            tools.register(InlineTool(name=name, description=description,
                                      args_model=model, handler=handler))
        system = DESIGNER_PROMPT + "\n\n" + hud.language()
        outcome = await run_agent_loop(
            llm, Tier.UTILITY, system,
            [{"role": "user", "content": designer_brief(
                payload.brief, payload.words, payload.replace)}],
            tools, actor=DESIGNER, trace_id=ctx.trace_id, max_iterations=5,
        )
        return HudCcOut(summary=outcome.text.strip()[:300] or "Shown on the HUD.",
                        shown=shown, fallback=False)

    registry.register(JobTypeSpec(
        type=HUD_API, input_model=HudApiIn, output_model=HudCcOut,
        execution="idempotent", handler=handle, requires=[],
        default_priority=2, timeout_s=180,
    ))
