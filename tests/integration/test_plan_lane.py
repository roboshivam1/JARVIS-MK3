# =============================================================================
# tests/integration/test_plan_lane.py - heavy work on the owner's Claude plan
# =============================================================================
#
# The promises:
#   - below the budget (70%), heavy work runs on Claude Code;
#   - past it, the owner is asked ONCE, with Yes / No buttons; background
#     work waits for his answer, the HUD (he is looking) uses the API;
#   - yes: the waiting work goes ahead on Claude Code until the window
#     resets; no, or no answer in time: it is redone on the API;
#   - the plan out of usage: the API, no question;
#   - the numbers come from Claude Code's own rate-limit events;
#   - the server's runner opens the worker socket for plan work only, and
#     draws on the HUD only through four doors, with its job's token.
# =============================================================================

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from jarvis.common.approvals import ApprovalStatus
from jarvis.common.ids import new_ulid, utc_now
from jarvis.common.jobs import Job, JobStatus
from jarvis.common.settings import CoreSettings
from jarvis.core.approvals.service import ApprovalService
from jarvis.core.db.database import Database
from jarvis.core.db.repos.approvals import ApprovalsRepo
from jarvis.core.db.repos.events import EventsRepo
from jarvis.core.db.repos.hud import HudRepo
from jarvis.core.db.repos.jobs import JobsRepo
from jarvis.core.db.repos.notifications import NotificationsRepo
from jarvis.core.gateway.workers import WorkerConnection
from jarvis.core.hud.service import HudService
from jarvis.core.hud.views import Sources
from jarvis.core.plan.usage import BUDGET_JOB, PlanUsage
from jarvis.core.queue.claude_code import ClaudeCodeRouter
from jarvis.core.queue.registry import JobContext, JobTypeRegistry
from jarvis.core.queue.registry_workers import ConnectedWorker, WorkerRegistry
from jarvis.jobs.claude_code import HudCcIn, register_claude_code_job_metadata
from jarvis.jobs.code import register_code_job_metadata
from jarvis.jobs.research import register_research_jobs
from jarvis.jobs.writing import register_writing_jobs
from jarvis.worker import hud_mcp
from jarvis.worker.claude_jobs import ClaudeJobs, HeadlessClaude, plan_reading
from jarvis.worker.reels import ClaudeResult

JAIPUR = ZoneInfo("Asia/Kolkata")


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2027, 1, 4, 6, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def world(db: Database) -> SimpleNamespace:
    events = EventsRepo(db)
    jobs = JobsRepo(db, events)
    approvals = ApprovalsRepo(db)
    clock = Clock()
    plan = PlanUsage(db, jobs, approvals, events, JAIPUR, clock=clock)
    registry = JobTypeRegistry()
    register_claude_code_job_metadata(registry)
    register_code_job_metadata(registry)
    register_research_jobs(registry, SimpleNamespace())          # type: ignore[arg-type]
    register_writing_jobs(registry, SimpleNamespace(), SimpleNamespace())  # type: ignore[arg-type]
    workers = WorkerRegistry()
    workers.register(ConnectedWorker(worker_id="vps-runner", capabilities={"claude-plan"},
                                     max_concurrency=2, version="0.1.0"))
    router = ClaudeCodeRouter(db, jobs, workers, registry, plan=plan)
    return SimpleNamespace(db=db, jobs=jobs, approvals=approvals, events=events, plan=plan,
                           clock=clock, router=router, workers=workers,
                           service=ApprovalService(approvals, jobs, events))


def _reading(used: float, resets_in: timedelta, clock: Clock, status: str = "allowed",
             ) -> dict[str, Any]:
    return {"status": status, "resets_at": (clock.now + resets_in).timestamp(),
            "windows": {"five_hour": {"utilization": used,
                                      "resets_at": (clock.now + resets_in).timestamp(),
                                      "warning": status != "allowed"}}}


async def _subagent(world: SimpleNamespace, agent: str = "researcher") -> Job:
    """What the orchestrator does with a route (run_subagent)."""
    route = await world.router.route(agent, "sodium-ion cells this year")
    job = Job(type=route.job_type, payload=route.payload,
              requires=route.requires or [], not_before=route.not_before,
              session_id=new_ulid(), trace_id=new_ulid())
    await world.jobs.create(job)
    if route.held:
        await world.plan.hold(job.id)
    return job


async def _question(world: SimpleNamespace) -> Any:
    [request] = await world.approvals.all_pending()
    return request


# -- the budget ---------------------------------------------------------------

async def test_below_the_budget_is_claude_code(world: SimpleNamespace) -> None:
    await world.plan.record(_reading(0.42, timedelta(hours=2), world.clock))
    job = await _subagent(world)
    assert job.type == "research.cc" and job.requires == ["claude-plan"]
    assert job.not_before is None
    assert await world.approvals.all_pending() == []
    assert "5-hour window 42%" in await world.plan.status_line()


async def test_past_the_budget_asks_once_and_waits(world: SimpleNamespace) -> None:
    await world.plan.record(_reading(0.74, timedelta(hours=2), world.clock))
    first = await _subagent(world)
    second = await _subagent(world, "writer")
    assert first.type == "research.cc" and first.not_before is not None   # parked
    assert second.not_before is not None
    request = await _question(world)                       # asked once, not twice
    assert "74%" in request.summary and "70%" in request.summary
    assert request.expires_ts - request.requested_ts == timedelta(minutes=15)
    assert (await world.jobs.get(request.job_id)).type == BUDGET_JOB  # type: ignore[union-attr]
    # The HUD does not wait: he is looking at it.
    assert await world.plan.decide(interactive=True) == "api"


async def test_yes_lets_the_waiting_work_go(world: SimpleNamespace) -> None:
    await world.plan.record(_reading(0.74, timedelta(hours=2), world.clock))
    held = await _subagent(world)
    request = await _question(world)
    assert await world.service.decide(request.id, approve=True)
    budget = await world.jobs.get(request.job_id)
    assert budget.status is JobStatus.QUEUED                # type: ignore[union-attr]
    await world.plan.approve(budget.payload["until"])       # type: ignore[union-attr]
    assert (await world.jobs.get(held.id)).not_before is None  # type: ignore[union-attr]
    assert await world.plan.decide(interactive=False) == "claude"
    assert await world.router.sweep() == 0                  # nothing handed to the API
    assert "allowed me past the budget" in await world.plan.status_line()


@pytest.mark.parametrize("answer", ["no", "silence"])
async def test_no_or_no_answer_sends_the_work_to_the_api(world: SimpleNamespace,
                                                          answer: str) -> None:
    await world.plan.record(_reading(0.74, timedelta(hours=2), world.clock))
    held = await _subagent(world)
    request = await _question(world)
    if answer == "no":
        assert await world.service.decide(request.id, approve=False)
    else:
        await world.db.execute("UPDATE approvals SET expires_ts = ? WHERE id = ?",
                               ((utc_now() - timedelta(minutes=1)).isoformat(), request.id))
        assert await world.service.sweep_expired() == 1
    assert await world.router.sweep() == 1
    assert (await world.jobs.get(held.id)).status is JobStatus.CANCELLED  # type: ignore[union-attr]
    [child] = await world.db.query(
        "SELECT type, payload FROM jobs WHERE parent_job_id = ?", (held.id,))
    assert child["type"] == "research.brief"
    assert json.loads(child["payload"]) == {"brief": "sodium-ion cells this year"}
    # Until the window resets, new work goes straight to the API, unasked.
    assert (await _subagent(world)).type == "research.brief"
    assert len(await world.approvals.all_pending()) == 0
    world.clock.now += timedelta(hours=2, minutes=1)
    assert (await _subagent(world)).type == "research.cc"


async def test_a_reset_window_closes_the_question(world: SimpleNamespace) -> None:
    await world.plan.record(_reading(0.74, timedelta(minutes=30), world.clock))
    held = await _subagent(world)
    request = await _question(world)
    world.clock.now += timedelta(minutes=31)
    assert await world.router.sweep() == 0
    assert (await world.jobs.get(held.id)).not_before is None  # type: ignore[union-attr]
    assert (await world.approvals.get(request.id)).status is ApprovalStatus.EXPIRED  # type: ignore[union-attr]


async def test_out_of_usage_is_the_api_without_a_question(world: SimpleNamespace) -> None:
    await world.plan.record(_reading(1.0, timedelta(hours=1), world.clock, status="rejected"))
    assert (await _subagent(world)).type == "research.brief"
    assert await world.approvals.all_pending() == []
    world.clock.now += timedelta(hours=1, minutes=1)
    assert await world.plan.decide(interactive=False) == "claude"


async def test_readings_come_back_with_finished_jobs(world: SimpleNamespace) -> None:
    job = Job(type="research.cc", status=JobStatus.SUCCEEDED, payload={"task": "t" * 12},
              requires=["claude-plan"], session_id=new_ulid(), trace_id=new_ulid(),
              finished_ts=utc_now(),
              result={"summary": "ok", "plan": _reading(0.81, timedelta(hours=3), world.clock)})
    await world.jobs.create(job)
    await world.router.sweep()
    assert round(await world.plan.used(), 2) == 0.81
    await world.router.sweep()                              # read once, not every tick
    assert len(await world.approvals.all_pending()) == 0


# -- reading Claude Code's own report -------------------------------------------

def test_rate_limit_events_become_a_reading() -> None:
    lines = [
        {"type": "system", "subtype": "init"},
        {"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed_warning", "resetsAt": 1767600000000,
            "rateLimitType": "five_hour", "utilization": 0.83}},
        {"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "resetsAt": 1768000000, "rateLimitType": "seven_day",
            "utilization": 41}},
        {"type": "result", "result": "done", "structured_output": {"summary": "s"}},
    ]
    reading = plan_reading("\n".join(json.dumps(x) for x in lines).encode())
    assert reading is not None
    assert reading["windows"]["five_hour"] == {"utilization": 0.83, "resets_at": 1767600000000,
                                               "warning": True}
    assert reading["windows"]["seven_day"]["utilization"] == 0.41
    assert plan_reading(b'{"type": "result"}') is None


def test_runs_stream_their_events_and_keep_jarvis_secrets_out(monkeypatch: Any) -> None:
    argv = HeadlessClaude("claude").command("hi", "Read")
    assert argv[argv.index("--output-format") + 1] == "stream-json" and "--verbose" in argv
    from jarvis.worker.claude_jobs import _runner_env
    monkeypatch.setenv("JARVIS_WORKER_TOKEN", "runner-secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-paid")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "plan-token")
    env = _runner_env()
    assert "JARVIS_WORKER_TOKEN" not in env and "ANTHROPIC_API_KEY" not in env
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "plan-token"


# -- the runner on the server ----------------------------------------------------

class Socket:
    def __init__(self, hello: dict[str, Any]) -> None:
        self.hello, self.sent = hello, []  # type: list[dict[str, Any]]

    async def receive_json(self) -> dict[str, Any]:
        return self.hello

    async def send_json(self, data: dict[str, Any]) -> None:
        self.sent.append(data)


async def _hello(world: SimpleNamespace, token: str, capabilities: list[str]) -> set[str] | None:
    socket = Socket({"v": 1, "kind": "worker.hello", "payload": {
        "worker_id": "w", "token": token, "capabilities": capabilities}})
    workers = WorkerRegistry()
    connection = WorkerConnection(
        socket, "full-token", workers, world.jobs, world.events,  # type: ignore[arg-type]
        None, JobTypeRegistry(), runner_token="runner-token")  # type: ignore[arg-type]
    if not await connection._handshake():
        return None
    worker = workers.get("w")
    return set(worker.capabilities) if worker else None


async def test_the_runner_token_opens_plan_work_only(world: SimpleNamespace) -> None:
    assert await _hello(world, "runner-token", ["claude-plan", "macos", "sandbox-exec"]) == {
        "claude-plan"}
    assert await _hello(world, "full-token", ["macos", "claude-code"]) == {"macos", "claude-code"}
    assert await _hello(world, "guess", ["claude-plan"]) is None


@pytest.fixture
async def hud(db: Database) -> HudService:
    return HudService(HudRepo(db), Sources(tz=JAIPUR))


async def _running_hud_job(world: SimpleNamespace, hud: HudService) -> tuple[Job, str]:
    job = Job(type="hud.cc", payload={"brief": "my week"}, requires=["claude-plan"],
              trace_id=new_ulid())
    await world.jobs.create(job)
    lease = {"worker_id": "vps-runner", "leased_ts": utc_now().isoformat(),
             "heartbeat_ts": utc_now().isoformat(), "ttl_s": 60}
    await world.db.execute("UPDATE jobs SET status = 'running', lease = ? WHERE id = ?",
                           (json.dumps(lease), job.id))
    return job, hud.job_token(job.id)


async def test_the_runner_draws_through_four_doors(world: SimpleNamespace, hud: HudService,
                                                   settings: CoreSettings) -> None:
    import time

    from jarvis.core.gateway.http import GatewayDeps, create_app
    from jarvis.core.observability.traces import TracesRepo

    deps = GatewayDeps(settings=settings, db=world.db, traces=TracesRepo(world.db),
                       started_monotonic=time.monotonic(), hud=hud, jobs=world.jobs)
    job, token = await _running_hud_job(world, hud)
    scene = {"title": "Plan", "blocks": [{"type": "note", "text": "**Hello**"}]}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(deps)),
                                 base_url="http://test") as c:
        assert (await c.post("/plan-hud/show", json={"job": job.id, "token": "x" * 64,
                                                     **scene})).status_code == 403
        shown = await c.post("/plan-hud/show", json={"job": job.id, "token": token, **scene})
        assert shown.status_code == 200 and "Shown on the HUD" in shown.json()["text"]
        guide = await c.post("/plan-hud/guide", json={"job": job.id, "token": token})
        assert "hud_show(title, blocks" in guide.json()["text"]
        scene_id = shown.json()["text"].split(" as ")[1].split(" ")[0]
        saved = await c.post("/plan-hud/save", json={"job": job.id, "token": token,
                                                     "name": "Morning Board", "scene": scene_id})
        assert "morning-board" in saved.json()["text"]
        await world.db.execute("UPDATE jobs SET status = 'succeeded', finished_ts = ? "
                               "WHERE id = ?", (utc_now().isoformat(), job.id))
        assert (await c.post("/plan-hud/guide", json={"job": job.id, "token": token})
                ).status_code == 403                        # the job is over: so is the token
    assert "Shown on the HUD" in await hud.recall("morning board")
    assert "Saved scenes (hud_recall): morning-board" in await hud.instructions(delegate=True)


def test_the_hud_mcp_server_speaks_the_protocol(monkeypatch: Any) -> None:
    init = hud_mcp.answer({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                           "params": {"protocolVersion": "2025-03-26"}})
    assert init is not None and init["result"]["protocolVersion"] == "2025-03-26"
    assert hud_mcp.answer({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    listed = hud_mcp.answer({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert [t["name"] for t in listed["result"]["tools"]] == ["guide", "peek", "show", "save"]  # type: ignore[index]
    calls: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(hud_mcp, "call_core",
                        lambda tool, args, env=None: calls.append((tool, args)) or "Shown")
    called = hud_mcp.answer({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                             "params": {"name": "show", "arguments": {"title": "T"}}})
    assert called["result"]["content"][0]["text"] == "Shown"  # type: ignore[index]
    assert calls == [("show", {"title": "T"})]
    bad = hud_mcp.answer({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                          "params": {"name": "bash", "arguments": {}}})
    assert bad is not None and "error" in bad


class HudClaude(HeadlessClaude):
    def __init__(self, ok: bool = True) -> None:
        super().__init__("claude")
        self.ok, self.seen = ok, []  # type: list[tuple[str, str, str]]

    async def run(self, prompt: str, tools: str, cwd: Path, timeout_s: int,
                  **kw: Any) -> ClaudeResult:
        self.seen.append((tools, kw["denied"], kw["mcp"]))
        env = json.loads(kw["mcp"])["mcpServers"]["hud"]["env"]
        if self.ok:
            Path(env["HUD_SHOWN"]).write_text("01SCENE\n")
        result = ClaudeResult(exit_code=0 if self.ok else 1, session_id="s",
                              structured={"summary": "Your week."} if self.ok else None,
                              text="done" if self.ok else "usage limit reached",
                              is_error=not self.ok, cost_usd=None)
        result.plan = {"status": "allowed", "windows": {}}
        return result


def _ctx() -> JobContext:
    async def noop(*_: Any) -> None: ...

    async def write(*_: Any) -> str:
        return "a"

    return JobContext(job_id="01J00000000000000000000000", trace_id="t", checkpoint=None,
                      save_checkpoint=noop, progress=noop, write_artifact=write, input_files={})


async def test_a_hud_job_on_the_runner(tmp_path: Path) -> None:
    claude = HudClaude()
    out = await ClaudeJobs(claude, tmp_path, core_url="ws://127.0.0.1:8321/ws/worker").hud(
        HudCcIn(brief="my week", token="tok"), _ctx())
    assert out.shown == ["01SCENE"] and out.plan == {"status": "allowed", "windows": {}}  # type: ignore[attr-defined]
    tools, denied, mcp = claude.seen[0]
    assert tools.split(",") == ["mcp__hud__guide", "mcp__hud__peek", "mcp__hud__show",
                                "mcp__hud__save"]
    assert "Bash" in denied and "Read" in denied
    env = json.loads(mcp)["mcpServers"]["hud"]["env"]
    assert env["HUD_URL"] == "http://127.0.0.1:8321" and env["HUD_TOKEN"] == "tok"
    out = await ClaudeJobs(HudClaude(ok=False), tmp_path).hud(HudCcIn(brief="my week"), _ctx())
    assert out.fallback is True                              # type: ignore[attr-defined]


async def test_a_waiting_hud_job_goes_to_the_api_quickly(world: SimpleNamespace) -> None:
    from jarvis.core.queue.registry import JobTypeSpec
    from jarvis.jobs.claude_code import HudCcOut
    from jarvis.jobs.hud import HudApiIn

    world.router._registry.register(JobTypeSpec(
        type="hud.api", input_model=HudApiIn, output_model=HudCcOut, execution="idempotent",
        requires=[], handler=lambda *_: None))  # type: ignore[arg-type,return-value]
    world.workers.unregister("vps-runner")
    job = Job(type="hud.cc", payload={"brief": "my week", "token": "secret"},
              requires=["claude-plan"], session_id=new_ulid(), trace_id=new_ulid())
    await world.jobs.create(job)
    await world.db.execute("UPDATE jobs SET created_ts = ? WHERE id = ?",
                           ((utc_now() - timedelta(minutes=1)).isoformat(), job.id))
    await world.router.sweep()                               # first sight of the gap
    world.router._missing_since = {k: v - timedelta(minutes=1)
                                   for k, v in world.router._missing_since.items()}
    assert await world.router.sweep() == 1
    [child] = await world.db.query("SELECT type, payload FROM jobs WHERE parent_job_id = ?",
                                   (job.id,))
    assert child["type"] == "hud.api"
    assert json.loads(child["payload"]) == {"brief": "my week"}   # the token stays behind


async def test_drawn_scenes_are_not_announced(world: SimpleNamespace) -> None:
    for job_type, status in (("hud.cc", "succeeded"), ("hud.api", "succeeded"),
                             ("hud.api", "failed"), ("research.cc", "succeeded")):
        job = Job(type=job_type, payload={}, session_id=new_ulid(), trace_id=new_ulid())
        await world.jobs.create(job)
        await world.db.execute(
            "UPDATE jobs SET status = ?, finished_ts = ?, error = ? WHERE id = ?",
            (status, utc_now().isoformat(), "boom" if status == "failed" else None, job.id))
    waiting = await NotificationsRepo(world.db).job_ids_awaiting_notification()
    kinds = [(await world.jobs.get(i)).type for i in waiting]  # type: ignore[union-attr]
    assert sorted(kinds) == ["hud.api", "research.cc"]


async def test_jarvis_only_writes_the_brief_when_the_plan_draws(
        world: SimpleNamespace, hud: HudService, settings: CoreSettings) -> None:
    from jarvis.core.orchestrator.agent import Orchestrator
    from tests.integration.test_hud import Screen

    seen: list[tuple[str, list[str]]] = []

    class LLM:
        async def complete(self, tier: Any, system: str, messages: Any, **kw: Any) -> Any:
            seen.append((system, [t.name for t in kw["tools"]]))
            return SimpleNamespace(call_id="c", text="Sir.", wants_tools=False, tool_calls=[])

    o = Orchestrator(LLM(), settings, world.jobs, world.events, world.router._registry,  # type: ignore[arg-type]
                     None, hud=hud, router=world.router, plan=world.plan)  # type: ignore[arg-type]
    await hud.set_display(Screen(), True)
    await o.respond([{"role": "user", "content": "show my week"}], session_id="s",
                    rolling_summary="", trace_id="t")
    system, tools = seen[-1]
    assert tools[-3:] == ["hud_recall", "hud_clear", "hud_request"] and "hud_show" not in tools
    assert "plan_usage" in tools
    assert "hud_request(brief)" in system and "Views:" not in system   # no language, no views

    world.workers.unregister("vps-runner")                   # no runner: he draws himself
    await o.respond([{"role": "user", "content": "show my week"}], session_id="s",
                    rolling_summary="", trace_id="t")
    system, tools = seen[-1]
    assert tools[-1] == "hud_show" and "Views:" in system
