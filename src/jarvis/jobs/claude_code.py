# =============================================================================
# src/jarvis/jobs/claude_code.py - the Claude Code shift, Core side
# =============================================================================
#
# Three subagents can run two ways. The API way is the original: the
# Core (or, for DAEDALUS, the Mac's sandbox) drives the model through
# the API, billed per token. The Claude Code way hands the same brief to
# `claude -p` on the Mac, billed to the owner's subscription.
#
#   engineer   (DAEDALUS)  code.task       <->  code.cc
#   researcher (ATHENA)    research.brief  <->  research.cc
#   writer     (CALLIOPE)  write.document  <->  write.cc
#
# Two machines can run the Claude Code versions:
#
#   the Mac      advertises "claude-code"  - preferred for code, which
#                                            keeps its projects there
#   the runner   advertises "claude-plan"  - Claude Code on the VPS, as
#                                            its own locked-down user;
#                                            always on, so preferred for
#                                            research, writing and the HUD
#
# The choice is made when the job is created (core/queue/claude_code.py),
# by setting the job's `requires` to the machine that should take it,
# and by the owner's plan budget (core/plan/usage.py). Claude Code jobs
# that cannot finish - the plan is out of usage, or nobody who can run
# them is online - are handed to the API version rather than left to rot.
#
# Metadata only here. The handlers live on the workers, the only places
# `claude` is installed and logged in.
# =============================================================================

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from jarvis.core.queue.registry import JobTypeRegistry, JobTypeSpec

CLAUDE_CODE = "claude-code"          # the Mac's capability tag
PLAN = "claude-plan"                 # the VPS runner's capability tag

CODE_CC = "code.cc"
RESEARCH_CC = "research.cc"
WRITE_CC = "write.cc"
HUD_CC = "hud.cc"
HUD_API = "hud.api"

# agent -> (Claude Code job type, API job type)
ROUTES: dict[str, tuple[str, str]] = {
    "engineer": (CODE_CC, "code.task"),
    "researcher": (RESEARCH_CC, "research.brief"),
    "writer": (WRITE_CC, "write.document"),
}


class ClaudeCodeIn(BaseModel):
    """One brief, plus any files it needs. input_artifacts is the name
    the worker gateway already ships files for."""

    model_config = ConfigDict(extra="forbid")

    task: str = Field(min_length=10)
    input_artifacts: list[str] = Field(default_factory=list)


class ClaudeCodeOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str
    report: str = ""
    filename: str = ""
    completed: bool = True
    # True when Claude Code could not do the work (usage limit) and the
    # Core should run the API version instead. The summary says so.
    fallback: bool = False
    cost_usd: float | None = None     # what the API would have charged
    # The plan's usage as Claude Code reported it during the run (see the
    # worker's plan_reading); the Core keeps the latest.
    plan: dict[str, Any] | None = None


class HudCcIn(BaseModel):
    """A HUD request for the scene artist: JARVIS's brief, the owner's
    own words, and a pass that lets this one job draw on the HUD."""

    model_config = ConfigDict(extra="forbid")

    brief: str = Field(min_length=3)
    words: str = ""
    replace: str | None = None
    token: str = ""


class HudCcOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str
    shown: list[str] = Field(default_factory=list)
    fallback: bool = False
    plan: dict[str, Any] | None = None

def register_claude_code_job_metadata(registry: JobTypeRegistry) -> None:
    registry.register(JobTypeSpec(
        type=HUD_CC, input_model=HudCcIn, output_model=HudCcOut,
        execution="idempotent", requires=[PLAN], default_priority=2,
        timeout_s=300, handler=None,
    ))
    for job_type, timeout_s in ((CODE_CC, 1800), (RESEARCH_CC, 900), (WRITE_CC, 900)):
        registry.register(JobTypeSpec(
            type=job_type,
            input_model=ClaudeCodeIn,
            output_model=ClaudeCodeOut,
            # A retry starts the brief over. Nothing outward happens
            # without the owner: pushes are denied outright.
            execution="idempotent",
            requires=[CLAUDE_CODE],
            default_priority=5,
            timeout_s=timeout_s,
            handler=None,
        ))
