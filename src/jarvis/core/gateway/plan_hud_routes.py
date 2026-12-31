# =============================================================================
# src/jarvis/core/gateway/plan_hud_routes.py - the HUD, for the plan's designer
# =============================================================================
#
# When a HUD scene is drawn on the owner's Claude plan, Claude Code on the
# server (the runner) does the drawing. It reaches the HUD only through
# these four doors, and only with the token minted for its one job:
#
#   POST /plan-hud/guide   the HUD language and today's views
#   POST /plan-hud/peek    one view's numbers - summaries, never rows
#   POST /plan-hud/show    put a scene on the HUD
#   POST /plan-hud/save    keep a scene under a name, to recall for free
#
# A token works only while its job is running. No gateway token here: the
# runner never holds one.
# =============================================================================

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from jarvis.common.jobs import JobStatus
from jarvis.core.db.repos.jobs import JobsRepo
from jarvis.core.hud.service import HudService
from jarvis.jobs.claude_code import HUD_CC


class _Call(BaseModel):
    model_config = ConfigDict(extra="forbid")
    job: str = Field(min_length=1, max_length=40)
    token: str = Field(min_length=1, max_length=128)


class _Peek(_Call):
    view: dict[str, Any]
    shape: str | None = None


class _Show(_Call):
    title: str
    blocks: list[dict[str, Any]]
    layout: str = "stack"
    replace: str | None = None


class _Save(_Call):
    name: str = Field(min_length=1, max_length=60)
    scene: str = Field(min_length=1, max_length=40)


def plan_hud_router(hud: HudService, jobs: JobsRepo) -> APIRouter:
    router = APIRouter(prefix="/plan-hud")

    async def admit(call: _Call) -> None:
        if not hud.check(call.job, call.token):
            raise HTTPException(status_code=403, detail="bad token")
        job = await jobs.get(call.job)
        if job is None or job.type != HUD_CC or job.status is not JobStatus.RUNNING:
            raise HTTPException(status_code=403, detail="that job is not drawing now")

    @router.post("/guide")
    async def guide(call: _Call) -> dict[str, str]:
        await admit(call)
        return {"text": hud.language()}

    @router.post("/peek")
    async def peek(call: _Peek) -> dict[str, str]:
        await admit(call)
        return {"text": await hud.peek(call.view, call.shape)}

    @router.post("/show")
    async def show(call: _Show) -> dict[str, str]:
        await admit(call)
        return {"text": await hud.show(call.title, call.blocks, layout=call.layout,
                                       replace=call.replace)}

    @router.post("/save")
    async def save(call: _Save) -> dict[str, str]:
        await admit(call)
        return {"text": await hud.save_as(call.name, call.scene)}

    return router
