# =============================================================================
# src/jarvis/core/queue/claude_code.py - which way a heavy job runs
# =============================================================================
#
# DECIDED AT CREATION. When JARVIS hands work to DAEDALUS, ATHENA or
# CALLIOPE, or asks for a HUD scene, the router picks:
#
#   1. a machine that can run Claude Code on the owner's plan -
#        code:                    the Mac when online, else the VPS runner
#        research, writing, HUD:  the VPS runner when online, else the Mac
#      (by setting the job's `requires` to that machine's tag), and
#   2. whether the plan budget allows it right now (core/plan/usage.py):
#      yes -> Claude Code; no -> the API version; waiting on the owner's
#      answer -> Claude Code, parked until he answers.
#
# No machine online, or no Claude Code version: the API version, as
# before.
#
# AND CORRECTED AFTERWARDS. A loop sweeps for Claude Code jobs that will
# not finish, and starts the API version in their place:
#
#   - the job came back with fallback=true: the plan ran out mid-task.
#   - the owner said no to the budget question (or did not answer):
#     parked jobs are withdrawn and redone on the API.
#   - the job is still queued and nobody who can run it has been online
#     for a while. Withdrawn and restarted on the API - but only where
#     the Core can run the API version itself. DAEDALUS's API version
#     needs the Mac's sandbox too, so his work simply waits.
#
# The same loop records the plan readings that come back with each
# Claude Code job, so the budget always works from the latest numbers.
#
# A replacement is a child job (parent_job_id) in the same session and
# trace, so its result is reported in the same conversation.
# =============================================================================

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from jarvis.common.ids import utc_now
from jarvis.common.jobs import Job, JobStatus
from jarvis.common.log import get_logger
from jarvis.core.db.database import Database
from jarvis.core.db.repos.jobs import JobsRepo
from jarvis.core.queue.registry import JobTypeRegistry
from jarvis.core.queue.registry_workers import WorkerRegistry
from jarvis.jobs.claude_code import CLAUDE_CODE, HUD_API, HUD_CC, PLAN, ROUTES

if TYPE_CHECKING:
    from jarvis.core.plan.usage import PlanUsage

log = get_logger("core.queue.claude_code")

_SWEEP_INTERVAL_S = 30.0
STUCK_AFTER = timedelta(minutes=10)
# A HUD scene is wanted now: if the runner is not there, draw it via the API.
HUD_STUCK_AFTER = timedelta(seconds=45)

# Claude Code job type -> API job type.
_API_FOR = {cc: api for cc, api in ROUTES.values()}
_API_FOR[HUD_CC] = HUD_API

_MACHINE_NAMES = {CLAUDE_CODE: "on the Mac", PLAN: "on the server"}


def api_payload(api_type: str, task: str, files: list[str]) -> dict[str, Any]:
    """The API job's payload: the same brief, in that job's field names."""
    if api_type == "code.task":
        return {"task": task, "input_artifacts": files}
    if api_type == "write.document":
        return {"brief": task, "source_artifacts": files}
    return {"brief": task}


def _replacement_payload(job: Job, api_type: str) -> dict[str, Any]:
    if api_type == HUD_API:
        return {k: job.payload[k] for k in ("brief", "words", "replace")
                if job.payload.get(k) is not None}
    return api_payload(api_type, str(job.payload.get("task", "")),
                       list(job.payload.get("input_artifacts", [])))


@dataclass
class Route:
    """Where a new job goes."""

    job_type: str
    payload: dict[str, Any]
    requires: list[str] | None = None       # None: the job type's own
    not_before: datetime | None = None
    held: bool = False                      # parked for the budget question
    via: str = ""                           # for JARVIS to say
    note: str = ""


class ClaudeCodeRouter:
    def __init__(
        self,
        db: Database,
        jobs: JobsRepo,
        workers: WorkerRegistry,
        registry: JobTypeRegistry,
        *,
        plan: "PlanUsage | None" = None,
        stuck_after: timedelta = STUCK_AFTER,
    ) -> None:
        self._db = db
        self._jobs = jobs
        self._workers = workers
        self._registry = registry
        self._plan = plan
        self._stuck_after = stuck_after
        self._missing_since: dict[str, datetime] = {}

    # -- at creation ------------------------------------------------------------

    def has(self, tag: str) -> bool:
        return any(tag in w.capabilities for w in self._workers.connected())

    def online(self) -> bool:
        return self.has(CLAUDE_CODE) or self.has(PLAN)

    def _machine(self, agent: str) -> str | None:
        order = (CLAUDE_CODE, PLAN) if agent == "engineer" else (PLAN, CLAUDE_CODE)
        return next((tag for tag in order if self.has(tag)), None)

    async def route(self, agent: str, task: str, files: list[str] | None = None,
                    ) -> Route | None:
        """Where this agent's job goes, or None when the agent has no
        Claude Code version - the caller then does what it always did."""
        pair = ROUTES.get(agent)
        if pair is None:
            return None
        cc_type, api_type = pair
        files = files or []
        api = Route(api_type, api_payload(api_type, task, files))
        machine = self._machine(agent)
        if machine is None or self._registry.get(cc_type) is None:
            return api
        decision = (await self._plan.decide(interactive=False)
                    if self._plan is not None else "claude")
        if decision == "api":
            api.note = "on the API - your Claude plan is past my budget"
            return api
        held = decision == "hold"
        return Route(
            cc_type, {"task": task, "input_artifacts": files}, requires=[machine],
            not_before=self._plan.hold_until() if held and self._plan else None,
            held=held, via=f" via Claude Code {_MACHINE_NAMES[machine]}",
            note=("waiting for your yes to go past my Claude budget" if held else ""),
        )

    async def hud_route(self) -> str:
        """"claude" or "api" for a HUD scene. The owner is looking at the
        HUD, so it never waits for the budget question."""
        if not self.has(PLAN) or self._registry.get(HUD_CC) is None:
            return "api"
        if self._plan is None:
            return "claude"
        return "claude" if await self._plan.decide(interactive=True) == "claude" else "api"

    # -- afterwards -------------------------------------------------------------

    async def run(self) -> None:
        while True:
            try:
                await self.sweep()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("claude code sweep failed - trying again shortly")
            await asyncio.sleep(_SWEEP_INTERVAL_S)

    async def sweep(self) -> int:
        """Record plan readings; hand unfinishable Claude Code jobs to the
        API. Returns how many were handed over."""
        moved = 0
        if self._plan is not None:
            await self._readings()
            for job_id in await self._plan.settle():
                job = await self._jobs.get(job_id)
                if job is None:
                    continue
                withdrawn = await self._jobs.transition(
                    job.id, JobStatus.QUEUED, JobStatus.CANCELLED,
                    set_fields={"error": "past the Claude budget - handed to the API"})
                if withdrawn:
                    moved += await self._hand_over(job, "the owner kept the Claude budget")
        for job in await self._candidates():
            if job.status is JobStatus.SUCCEEDED:
                if (job.result or {}).get("fallback"):
                    moved += await self._hand_over(job, "Claude Code was out of usage")
            elif job.status is JobStatus.QUEUED and await self._stuck(job):
                spec = self._registry.get(_API_FOR[job.type])
                if spec is None or spec.requires:
                    continue        # the API version needs a worker too: wait
                withdrawn = await self._jobs.transition(
                    job.id, JobStatus.QUEUED, JobStatus.CANCELLED,
                    set_fields={"error": "nobody who runs Claude Code is online - "
                                         "handed to the API version"},
                )
                if withdrawn:
                    moved += await self._hand_over(job, "no Claude Code machine online")
        return moved

    async def _readings(self) -> None:
        """Feed the plan the readings that came back with finished jobs."""
        assert self._plan is not None
        since = (await self._db.query_one(
            "SELECT value FROM plan_state WHERE key = 'read_through'"))
        mark = since["value"].strip('"') if since else ""
        types = list(_API_FOR)
        marks = ", ".join("?" * len(types))
        rows = await self._db.query(
            f"SELECT id, result, finished_ts FROM jobs WHERE type IN ({marks}) "
            f"AND finished_ts IS NOT NULL AND finished_ts > ? AND result LIKE '%\"plan\"%' "
            f"ORDER BY finished_ts LIMIT 50", (*types, mark))
        for row in rows:
            try:
                await self._plan.record((json.loads(row["result"]) or {}).get("plan"))
            except (ValueError, TypeError):
                pass
            mark = row["finished_ts"]
        if rows:
            await self._db.execute(
                "INSERT OR REPLACE INTO plan_state (key, value, updated_ts) VALUES (?, ?, ?)",
                ("read_through", json.dumps(mark), utc_now().isoformat()))

    async def _candidates(self) -> list[Job]:
        types = list(_API_FOR)
        marks = ", ".join("?" * len(types))
        rows = await self._db.query(
            f"SELECT j.id FROM jobs j WHERE j.type IN ({marks}) "
            f"AND j.status IN ('queued', 'succeeded') "
            f"AND NOT EXISTS (SELECT 1 FROM jobs c WHERE c.parent_job_id = j.id) "
            f"ORDER BY j.id LIMIT 50",
            types,
        )
        found = [await self._jobs.get(str(r["id"])) for r in rows]
        return [job for job in found if job is not None]

    async def _stuck(self, job: Job) -> bool:
        if job.not_before is not None and job.not_before > utc_now():
            return False                      # parked for the budget question
        needed = frozenset(job.requires)
        key = ",".join(sorted(needed))
        if any(needed.issubset(w.capabilities) for w in self._workers.connected()):
            self._missing_since.pop(key, None)
            return False
        now = utc_now()
        since = self._missing_since.setdefault(key, now)
        limit = (min(self._stuck_after, HUD_STUCK_AFTER) if job.type == HUD_CC
                 else self._stuck_after)
        return now - max(job.created_ts, since) >= limit

    async def _hand_over(self, job: Job, why: str) -> int:
        api_type = _API_FOR[job.type]
        spec = self._registry.get(api_type)
        if spec is None:
            log.warning("no API version registered", extra={"job_type": api_type})
            return 0
        replacement = Job(
            type=api_type,
            payload=_replacement_payload(job, api_type),
            priority=job.priority,
            requires=spec.requires,
            session_id=job.session_id,
            parent_job_id=job.id,
            trace_id=job.trace_id,
        )
        await self._jobs.create(replacement)
        log.info("claude code job handed to the API", extra={
            "job_id": job.id, "replacement": replacement.id, "why": why,
        })
        return 1
