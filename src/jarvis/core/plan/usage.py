# =============================================================================
# src/jarvis/core/plan/usage.py - how much of the owner's Claude plan is used
# =============================================================================
#
# Heavy work - research, writing, code, the HUD - runs on the owner's
# Claude subscription through Claude Code. The plan has usage windows (a
# rolling five hours, and a week), shared with his own use of Claude.
# This keeps JARVIS's share sensible without ever stopping work cold:
#
#   below the budget (70%)        Claude Code
#   past it, owner said yes       Claude Code until that window resets
#   past it, no answer yet        background work waits for the answer;
#                                 the HUD (he is looking at it) uses the API
#   past it, owner said no,       the API until that window resets
#     or did not answer in time
#   the plan is out (100%)        the API until it resets, no question
#
# The question is asked once per window, as an ordinary approval with
# Yes / No buttons. It is not a hard stop: a job that is already running
# finishes on Claude Code even if it carries usage past the line.
#
# WHERE THE NUMBERS COME FROM. Claude Code reports the plan's state on
# every run (its rate-limit events); the runner passes that back with
# each job's result and the Core records it here. Between runs the
# reading can be stale - the owner's own chats use the same windows -
# which is exactly why this is an alert, not a meter.
# =============================================================================

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict

from jarvis.common.approvals import ApprovalRequest
from jarvis.common.capabilities import Gate
from jarvis.common.events import Event, EventKind
from jarvis.common.ids import new_ulid, utc_now
from jarvis.common.jobs import Approval, Job, JobStatus
from jarvis.common.log import get_logger
from jarvis.core.db.database import Database
from jarvis.core.db.repos.approvals import ApprovalsRepo
from jarvis.core.db.repos.events import EventsRepo
from jarvis.core.db.repos.jobs import JobsRepo
from jarvis.core.queue.registry import JobContext, JobTypeRegistry, JobTypeSpec

log = get_logger("core.plan")

BUDGET_JOB = "plan.budget"
_WINDOW_NAMES = {"five_hour": "5-hour window", "seven_day": "weekly limit"}
_HOLD_FOR = timedelta(hours=12)        # "until the owner answers" - the question ends sooner


def _when(value: Any) -> datetime | None:
    """A reset time as Claude Code reports it - epoch seconds or
    milliseconds, or an ISO string - as an aware datetime."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        seconds = value / 1000 if value > 1e12 else value
        return datetime.fromtimestamp(seconds, tz=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


class PlanUsage:
    def __init__(self, db: Database, jobs: JobsRepo, approvals: ApprovalsRepo,
                 events: EventsRepo, tz: ZoneInfo, *, budget_pct: int = 70,
                 question_minutes: int = 15,
                 clock: Callable[[], datetime] = utc_now) -> None:
        self._db = db
        self._jobs = jobs
        self._approvals = approvals
        self._events = events
        self._tz = tz
        self.budget = max(1, min(budget_pct, 100)) / 100
        self._question_for = timedelta(minutes=question_minutes)
        self._clock = clock

    # -- state ------------------------------------------------------------------

    async def _get(self, key: str, default: Any = None) -> Any:
        row = await self._db.query_one("SELECT value FROM plan_state WHERE key = ?", (key,))
        return json.loads(row["value"]) if row else default

    async def _set(self, key: str, value: Any) -> None:
        await self._db.execute(
            "INSERT OR REPLACE INTO plan_state (key, value, updated_ts) VALUES (?, ?, ?)",
            (key, json.dumps(value), self._clock().isoformat()))

    async def windows(self) -> dict[str, dict[str, Any]]:
        return dict(await self._get("windows", {}))

    # -- readings ---------------------------------------------------------------

    async def record(self, reading: dict[str, Any] | None) -> None:
        """A run's report of the plan's state (see the worker's
        plan_reading)."""
        if not reading:
            return
        windows = await self.windows()
        for name, window in (reading.get("windows") or {}).items():
            if name not in _WINDOW_NAMES or not isinstance(window, dict):
                continue
            reset = _when(window.get("resets_at"))
            utilization = window.get("utilization")
            old = windows.get(name, {})
            if utilization is None and window.get("warning"):
                # Claude Code warned without a number: count it as at
                # the budget, at least.
                utilization = max(float(old.get("utilization") or 0), self.budget)
            windows[name] = {
                "utilization": (round(float(utilization), 4) if utilization is not None
                                else old.get("utilization")),
                "resets_at": reset.isoformat() if reset else old.get("resets_at"),
            }
        await self._set("windows", windows)
        if reading.get("status") == "rejected":
            until = _when(reading.get("resets_at")) or (self._clock() + timedelta(hours=1))
            await self._set("rejected_until", until.isoformat())
            log.warning("claude plan out of usage", extra={"until": until.isoformat()})

    def _live(self, windows: dict[str, dict[str, Any]], now: datetime) -> dict[str, float]:
        """Utilization of each window that has not reset since it was read."""
        live = {}
        for name, window in windows.items():
            reset = _when(window.get("resets_at"))
            if reset is not None and reset <= now:
                continue
            live[name] = float(window.get("utilization") or 0)
        return live

    async def used(self) -> float:
        """The fullest window, 0 to 1."""
        live = self._live(await self.windows(), self._clock())
        return max(live.values(), default=0.0)

    async def status_line(self) -> str:
        """For "how much Claude have you used?"."""
        now = self._clock()
        windows = await self.windows()
        live = self._live(windows, now)
        if not windows:
            return "No reading of your Claude plan yet - one comes with the next job."
        parts = []
        for name in ("five_hour", "seven_day"):
            if name in windows:
                pct = round(live.get(name, 0) * 100)
                reset = _when(windows[name].get("resets_at"))
                parts.append(f"{_WINDOW_NAMES[name]} {pct}%"
                             + (f" (resets {self._clock_text(reset)})" if reset and reset > now
                                else ""))
        line = "Claude plan: " + ", ".join(parts) + f". Budget for me: {round(self.budget * 100)}%."
        for key, text in (("rejected_until", "Out of usage until"),
                          ("approved_until", "You allowed me past the budget until"),
                          ("declined_until", "Using the API until")):
            until = _when(await self._get(key))
            if until and until > now:
                line += f" {text} {self._clock_text(until)}."
        return line

    def _clock_text(self, moment: datetime | None) -> str:
        if moment is None:
            return "soon"
        local = moment.astimezone(self._tz)
        today = self._clock().astimezone(self._tz).date()
        text = local.strftime("%I:%M %p").lstrip("0")
        return text if local.date() == today else local.strftime("%a ") + text

    # -- the decision -------------------------------------------------------------

    async def decide(self, *, interactive: bool) -> str:
        """"claude", "api" or "hold" for a job about to be created.
        "hold" means: create it on Claude Code, but parked until the
        owner answers the budget question."""
        now = self._clock()
        rejected = _when(await self._get("rejected_until"))
        if rejected and now < rejected:
            return "api"
        live = self._live(await self.windows(), now)
        if max(live.values(), default=0.0) < self.budget:
            return "claude"
        approved = _when(await self._get("approved_until"))
        if approved and now < approved:
            return "claude"
        declined = _when(await self._get("declined_until"))
        if declined and now < declined:
            return "api"
        await self._ask(live, now)
        return "api" if interactive else "hold"

    def hold_until(self) -> datetime:
        return self._clock() + _HOLD_FOR

    async def hold(self, job_id: str) -> None:
        held = list(await self._get("held", []))
        held.append(job_id)
        await self._set("held", held[-50:])

    # -- the question ---------------------------------------------------------------

    async def _ask(self, live: dict[str, float], now: datetime) -> None:
        question = await self._get("question")
        if question:
            return
        over = {name: used for name, used in live.items() if used >= self.budget}
        windows = await self.windows()
        name = max(over, key=lambda n: over[n]) if over else "five_hour"
        resets = [r for r in (_when(windows.get(n, {}).get("resets_at")) for n in over)
                  if r is not None]
        until = max(resets, default=now + timedelta(hours=5))
        pct = round(over.get(name, self.budget) * 100)
        job = Job(type=BUDGET_JOB, status=JobStatus.AWAITING_APPROVAL, priority=1,
                  payload={"until": until.isoformat()},
                  approval=Approval(gate=Gate.SPEND.value, requested_ts=now),
                  trace_id=new_ulid())
        await self._jobs.create(job)
        request = ApprovalRequest(
            job_id=job.id, gate=Gate.SPEND, actor="jarvis", tool="claude_plan",
            summary=f"I've used {pct}% of your Claude {_WINDOW_NAMES[name]} "
                    f"(my budget is {round(self.budget * 100)}%).",
            detail=(f"Keep using your plan until it resets at {self._clock_text(until)}? "
                    f"Yes: work stays on Claude Code. No - or no answer in "
                    f"{int(self._question_for.total_seconds() // 60)} minutes - and it "
                    f"goes to the API until then. Work already running finishes either way."),
            requested_ts=now, expires_ts=now + self._question_for, trace_id=job.trace_id)
        await self._approvals.create(request)
        await self._events.append(Event(
            kind=EventKind.JOB_AWAITING_APPROVAL, source="core.plan", job_id=job.id,
            trace_id=job.trace_id,
            payload={"approval_id": request.id, "gate": Gate.SPEND.value,
                     "actor": "jarvis", "tool": "claude_plan", "summary": request.summary}))
        await self._set("question", {"job_id": job.id, "until": until.isoformat()})
        log.info("asked about the claude plan budget", extra={"used_pct": pct})

    async def approve(self, until: str) -> str:
        """The owner said yes (the budget job ran). Releases held work."""
        await self._set("approved_until", until)
        released = await self._release()
        log.info("claude plan budget lifted", extra={"until": until, "released": released})
        return (f"Carrying on with your Claude plan until "
                f"{self._clock_text(_when(until))}.")

    async def _release(self) -> int:
        await self._set("question", None)
        held = list(await self._get("held", []))
        await self._set("held", [])
        for job_id in held:
            await self._db.execute(
                "UPDATE jobs SET not_before = NULL WHERE id = ? AND status = 'queued'",
                (job_id,))
        return len(held)

    async def settle(self) -> list[str]:
        """Check the open question. Returns the ids of held jobs that must
        now go to the API (the owner said no, or did not answer)."""
        question = await self._get("question")
        if not question:
            return []
        now = self._clock()
        job = await self._jobs.get(question["job_id"])
        until = _when(question["until"])
        if until is not None and now >= until:
            # The window reset before anyone answered: nothing to decide.
            if job is not None and job.status is JobStatus.AWAITING_APPROVAL:
                await self._jobs.transition(job.id, JobStatus.AWAITING_APPROVAL,
                                            JobStatus.CANCELLED,
                                            set_fields={"error": "window reset", "approval": None})
                pending = await self._approvals.pending_for_job(job.id)
                if pending is not None:
                    from jarvis.common.approvals import ApprovalStatus
                    await self._approvals.resolve(pending.id, ApprovalStatus.EXPIRED,
                                                  "window reset")
            await self._release()
            return []
        if job is not None and job.status in (JobStatus.AWAITING_APPROVAL, JobStatus.QUEUED,
                                              JobStatus.LEASED, JobStatus.RUNNING,
                                              JobStatus.SUCCEEDED):
            return []          # still open, or yes (approve() does the rest)
        # Cancelled (said no, or timed out), failed, or gone: the API.
        await self._set("declined_until", question["until"])
        await self._set("question", None)
        held = list(await self._get("held", []))
        await self._set("held", [])
        log.info("claude plan budget kept", extra={"until": question["until"],
                                                    "to_api": len(held)})
        return held


class _BudgetIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    until: str


class _BudgetOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    summary: str


def register_plan_jobs(registry: JobTypeRegistry, plan: PlanUsage) -> None:
    """The budget question is a job so it can use the ordinary approval
    buttons: approved, it runs, and running is what lifts the budget."""

    async def lift(payload: BaseModel, ctx: JobContext) -> BaseModel:
        assert isinstance(payload, _BudgetIn)
        return _BudgetOut(summary=await plan.approve(payload.until))

    registry.register(JobTypeSpec(
        type=BUDGET_JOB, input_model=_BudgetIn, output_model=_BudgetOut,
        execution="idempotent", requires=[], default_priority=1, timeout_s=60,
        handler=lift,
    ))
