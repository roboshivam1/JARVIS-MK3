# =============================================================================
# src/jarvis/worker/claude_jobs.py - the Claude Code shift, Mac side
# =============================================================================
#
# DAEDALUS, ATHENA and CALLIOPE as `claude -p` runs on the owner's
# subscription. Same briefs, same kind of result as the API versions -
# a summary for chat and a file - from a different engine.
#
# WHERE EACH RUNS
#   code.cc      in the DAEDALUS workspace (~/Desktop/jarvismk3-sandbox),
#                so projects persist between tasks exactly as before.
#   research.cc  in a throwaway folder; the brief comes back as brief.md.
#   write.cc     in a throwaway folder, with any source files in sources/;
#                the piece comes back as document.md.
#
# WHAT CLAUDE CODE MAY DO
#   Its own sandbox wraps every shell command: writes only inside the
#   run folder (and temp), network only to the Python package index,
#   and no retrying outside the sandbox. failIfUnavailable makes a Mac
#   without the sandbox refuse the run rather than run unguarded.
#   File tools (Read/Write/Edit) follow permission rules instead: edits
#   are accepted inside the run folder; reads of keys and .env files are
#   denied. git push and gh are denied outright - publishing stays a
#   decision for the owner, as with the API DAEDALUS.
#
# WHEN THE PLAN IS OUT OF USAGE
#   The job does not retry for hours. It finishes with fallback=true and
#   says so; the Core starts the API version in its place.
#
# TWO MACHINES
#   The Mac advertises "claude-code"; the Claude Code runner on the server
#   advertises "claude-plan". Both run these handlers; the server runner
#   also draws HUD scenes (hud.cc), through four HUD tools and nothing
#   else. Every run reports the plan's usage windows (Claude Code's
#   rate-limit events) back to the Core with its result.
# =============================================================================

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from jarvis.common.log import get_logger
from jarvis.core.queue.registry import JobContext, JobTypeRegistry, JobTypeSpec
from jarvis.jobs.claude_code import (
    CLAUDE_CODE,
    CODE_CC,
    HUD_CC,
    PLAN,
    RESEARCH_CC,
    WRITE_CC,
    ClaudeCodeIn,
    ClaudeCodeOut,
    HudCcIn,
    HudCcOut,
)
from jarvis.subagents.researcher import ATHENA_PERSONA_V1
from jarvis.subagents.writer import CALLIOPE_PERSONA_V1
from jarvis.worker.reels import (
    ClaudeResult,
    UsageLimited,
    _interrupt,
    _parse_result,
    _raise_for,
    _subscription_env,
)

log = get_logger("worker.claude_jobs")

_MAX_DELIVERY_BYTES = 20 * 1024 * 1024
_MAX_DELIVERIES = 5

# Every shell command Claude Code runs goes through this sandbox.
SANDBOX: dict[str, Any] = {
    "sandbox": {
        "enabled": True,
        "allowUnsandboxedCommands": False,
        "failIfUnavailable": True,
        "network": {
            "allowedDomains": ["pypi.org", "files.pythonhosted.org"],
            "strictAllowlist": True,
        },
    },
}

_DENIED = ",".join([
    "Bash(git push *)", "Bash(git push)", "Bash(gh *)", "Bash(sudo *)",
    "Read(~/.ssh/**)", "Read(~/.aws/**)", "Read(~/.config/gh/**)",
    "Read(**/.env)", "Read(**/.env.*)",
])

_TOOLS = {
    CODE_CC: "Read,Write,Edit,Glob,Grep,Bash,WebSearch,WebFetch",
    RESEARCH_CC: "WebSearch,WebFetch,Read,Write,Edit",
    WRITE_CC: "Read,Write,Edit,Glob,Grep,WebSearch,WebFetch",
    HUD_CC: "mcp__hud__guide,mcp__hud__peek,mcp__hud__show,mcp__hud__save",
}
# A HUD scene needs nothing but the four HUD tools.
_HUD_DENIED = "Bash,Read,Write,Edit,Glob,Grep,WebSearch,WebFetch,Task"

_REPORT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {"type": "string",
                    "description": "Two to four sentences for a phone screen."},
        "completed": {"type": "boolean"},
        "deliver": {"type": "array", "items": {"type": "string"},
                    "description": "Paths, relative to the working folder, of "
                                   "files to send to the owner."},
    },
    "required": ["summary", "completed"],
}

_UNATTENDED = (
    "You are running unattended for the owner, through his assistant JARVIS. "
    "Nobody can answer a question: make reasonable calls and say what you "
    "assumed. Shell commands run in a sandbox: only this folder is writable "
    "and the network reaches the Python package index only."
)

_DAEDALUS = """\
You are DAEDALUS, the engineer of a personal AI system, working in the
owner's sandbox workspace. Projects live in projects/<name>/; one-off
work goes in scratch/. Before changing an existing project, read its
structure. Commit each working piece to git locally with a clear
message. Never push - publishing is the owner's decision. Compute
answers rather than recalling them: write the code, run it, check the
output. Files the owner should see (a chart, a report, a dataset) go in
"deliver"; project source does not need delivering."""


def code_prompt(task: str, inbox: str | None) -> str:
    files = (f"\n\nFiles for this task are in {inbox}/." if inbox else "")
    return (f"{_DAEDALUS}\n\n{_UNATTENDED}\n\nTask:\n{task}{files}\n\n"
            f"Finish with a summary, whether you completed the task, and "
            f"anything to deliver.")


def research_prompt(task: str) -> str:
    return (f"{ATHENA_PERSONA_V1}\n{_UNATTENDED}\n\nWrite the finished document "
            f"to brief.md in this folder - nothing else goes in that file.\n\n"
            f"Brief:\n{task}\n\nReturn the document's Summary section as the "
            f"summary.")


def write_prompt(task: str, sources: list[str]) -> str:
    listed = ("\n\nSource material, read it first:\n"
              + "\n".join(f"- sources/{name}" for name in sources)) if sources else ""
    return (f"{CALLIOPE_PERSONA_V1}\n{_UNATTENDED}\n\nWrite the finished piece "
            f"to document.md in this folder, as markdown with a # title.{listed}"
            f"\n\nBrief:\n{task}\n\nReturn two or three sentences on what you "
            f"wrote as the summary.")


_HUD_DESIGNER = """\
You draw one scene on the owner's HUD - a screen beside his assistant,
JARVIS - from JARVIS's brief. Call the guide tool first: it gives the HUD
language and the views of his records. Fill blocks with "data" references
(peek at a view if you need its numbers to decide). Clear, few blocks, the
point first. Show it once; if it is refused, fix what it says and show
again. If it is a scene he will want again (a weekly review, a standing
dashboard), save it under a short name. You have only these four tools."""


def hud_prompt(brief: str, words: str, replace: str | None) -> str:
    parts = [_HUD_DESIGNER, "", f"JARVIS's brief: {brief}"]
    if words:
        parts.append(f"The owner said: {words}")
    if replace:
        parts.append(f"Replace scene {replace} (pass replace={replace} to show).")
    parts.append("Return one line saying what you showed as the summary.")
    return "\n".join(parts)


def hud_mcp_config(core_url: str, job_id: str, token: str, shown: Path) -> str:
    """The --mcp-config for one HUD job: the stdio server above, with
    this job's token and nothing else from this process's environment."""
    http = re.sub(r"^ws", "http", core_url)
    http = re.sub(r"/ws/worker/?$", "", http)
    return json.dumps({"mcpServers": {"hud": {
        "type": "stdio",
        "command": sys.executable,
        "args": ["-m", "jarvis.worker.hud_mcp"],
        "env": {"HUD_URL": http, "HUD_JOB": job_id, "HUD_TOKEN": token,
                "HUD_SHOWN": str(shown), "PATH": os.environ.get("PATH", "")},
    }}})


def _runner_env() -> dict[str, str]:
    """Claude Code's environment: the subscription's, minus JARVIS's own
    settings - the worker token never reaches a model's shell."""
    return {k: v for k, v in _subscription_env().items() if not k.startswith("JARVIS_")}


def plan_reading(stdout: bytes) -> dict[str, Any] | None:
    """The plan's state, from Claude Code's rate-limit events (stream-json).

    Returns {"status", "resets_at", "windows": {name: {utilization (0-1),
    resets_at, warning}}} - or None when the run reported nothing."""
    reading: dict[str, Any] = {"windows": {}}
    seen = False
    for line in stdout.decode(errors="replace").splitlines():
        line = line.strip()
        if not line.startswith("{") or "rate_limit" not in line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "rate_limit_event":
            continue
        info = event.get("rate_limit_info") or {}
        if not isinstance(info, dict):
            continue
        seen = True
        status = str(info.get("status") or "")
        kind = str(info.get("rateLimitType") or "five_hour")
        reading["status"] = status
        reading["resets_at"] = info.get("resetsAt")
        windows = reading["windows"]
        unified = info.get("unifiedWindows") or {}
        if isinstance(unified, dict):
            for name, window in unified.items():
                if isinstance(window, dict):
                    windows[name] = {"utilization": _fraction(window.get("utilization")),
                                     "resets_at": window.get("resetsAt"),
                                     "warning": False}
        if kind in ("five_hour", "seven_day"):
            entry = windows.setdefault(kind, {})
            if info.get("utilization") is not None:
                entry["utilization"] = _fraction(info.get("utilization"))
            entry.setdefault("utilization", None)
            if info.get("resetsAt") is not None:
                entry["resets_at"] = info.get("resetsAt")
            entry["warning"] = status in ("allowed_warning", "rejected")
            if status == "rejected":
                entry["utilization"] = 1.0
    return reading if seen else None


def _fraction(value: Any) -> float | None:
    """Usage as a fraction; Claude Code may report 0-1 or a percentage."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return round(number / 100 if number > 1.0 else number, 4)


class HeadlessClaude:
    """`claude -p` in a chosen folder, with the sandbox and rules above."""

    def __init__(self, claude_bin: str) -> None:
        self._bin = claude_bin

    def command(self, prompt: str, tools: str, *, mcp: str | None = None,
                denied: str = _DENIED) -> list[str]:
        # NOT --bare: that skips the subscription login. stream-json, so
        # the plan's rate-limit events come with the result.
        command = [
            self._bin, "-p", prompt,
            "--output-format", "stream-json", "--verbose",
            "--json-schema", json.dumps(_REPORT_SCHEMA),
            "--permission-mode", "acceptEdits",
            "--permission-prompts", "none",
            "--allowedTools", tools,
            "--disallowedTools", denied,
            "--settings", json.dumps(SANDBOX),
        ]
        if mcp is not None:
            command += ["--mcp-config", mcp, "--strict-mcp-config"]
        return command

    async def run(self, prompt: str, tools: str, cwd: Path, timeout_s: int, *,
                  mcp: str | None = None, denied: str = _DENIED) -> ClaudeResult:
        process = await asyncio.create_subprocess_exec(
            *self.command(prompt, tools, mcp=mcp, denied=denied),
            cwd=cwd,
            env=_runner_env(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout_s)
        except asyncio.CancelledError:
            await _interrupt(process)
            raise
        except asyncio.TimeoutError:
            await _interrupt(process)
            raise RuntimeError(
                f"Claude Code took longer than {timeout_s}s and was interrupted") from None
        result = _parse_result(process.returncode or 0, _result_line(stdout), stderr)
        result.plan = plan_reading(stdout)
        return result


def _result_line(stdout: bytes) -> bytes:
    """The stream's final result event, on its own (what _parse_result reads)."""
    for line in reversed(stdout.splitlines()):
        if b'"type":"result"' in line.replace(b" ", b""):
            return line
    return stdout


_OUT_OF_USAGE = ("Claude Code is out of usage for now, so this is being "
                 "redone through the API.")


class ClaudeJobs:
    """The three handlers, sharing one runner and one workspace."""

    def __init__(self, claude: HeadlessClaude, workspace: Path, *,
                 core_url: str = "ws://127.0.0.1:8321/ws/worker") -> None:
        self._claude = claude
        self._workspace = workspace
        self._core_url = core_url
        self._plan: dict[str, dict[str, Any] | None] = {}

    def _reading(self, ctx: JobContext) -> dict[str, Any] | None:
        return self._plan.pop(ctx.job_id, None)

    async def _run(self, job_type: str, prompt: str, cwd: Path, ctx: JobContext,
                   timeout_s: int, *, mcp: str | None = None,
                   ) -> tuple[ClaudeResult | None, dict[str, Any]]:
        await ctx.progress("Claude Code starting")
        result = await self._claude.run(
            prompt, _TOOLS[job_type], cwd, timeout_s, mcp=mcp,
            denied=_HUD_DENIED if job_type == HUD_CC else _DENIED)
        self._plan[ctx.job_id] = result.plan
        try:
            _raise_for(result, job_type)
        except UsageLimited:
            log.warning("claude code out of usage - asking for the API version",
                        extra={"job_id": ctx.job_id})
            if result.plan is None:
                self._plan[ctx.job_id] = {"status": "rejected", "windows": {}}
            return None, {}
        return result, result.structured or {}

    async def hud(self, payload: BaseModel, ctx: JobContext) -> BaseModel:
        assert isinstance(payload, HudCcIn)
        folder = Path(tempfile.mkdtemp(prefix="jarvis-hud-"))
        shown_file = folder / "shown.txt"
        try:
            mcp = hud_mcp_config(self._core_url, ctx.job_id, payload.token, shown_file)
            result, report = await self._run(
                HUD_CC, hud_prompt(payload.brief, payload.words, payload.replace),
                folder, ctx, 280, mcp=mcp)
            shown = (shown_file.read_text().split() if shown_file.is_file() else [])
            if result is None:
                return HudCcOut(summary=_OUT_OF_USAGE, shown=shown,
                                fallback=not shown, plan=self._reading(ctx))
            return HudCcOut(summary=str(report.get("summary") or result.text)[:300],
                            shown=shown, plan=self._reading(ctx))
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    async def code(self, payload: BaseModel, ctx: JobContext) -> BaseModel:
        assert isinstance(payload, ClaudeCodeIn)
        self._workspace.mkdir(parents=True, exist_ok=True)
        inbox: str | None = None
        if ctx.input_files:
            folder = self._workspace / "scratch" / f"inbox-{ctx.job_id[-8:].lower()}"
            folder.mkdir(parents=True, exist_ok=True)
            for name, content in ctx.input_files.items():
                (folder / Path(name).name).write_bytes(content)
            inbox = str(folder.relative_to(self._workspace))
        result, report = await self._run(
            CODE_CC, code_prompt(payload.task, inbox), self._workspace, ctx, 1740)
        if result is None:
            return ClaudeCodeOut(summary=_OUT_OF_USAGE, completed=False, fallback=True,
                                 plan=self._reading(ctx))
        sent = await self._deliver(self._workspace, report.get("deliver") or [], ctx)
        return ClaudeCodeOut(
            summary=str(report.get("summary") or result.text)[:600],
            report=result.text,
            filename=sent[-1] if sent else "",
            completed=bool(report.get("completed", True)),
            cost_usd=result.cost_usd,
            plan=self._reading(ctx),
        )

    async def research(self, payload: BaseModel, ctx: JobContext) -> BaseModel:
        assert isinstance(payload, ClaudeCodeIn)
        return await self._document(
            RESEARCH_CC, research_prompt(payload.task), "brief.md", ctx, {})

    async def write(self, payload: BaseModel, ctx: JobContext) -> BaseModel:
        assert isinstance(payload, ClaudeCodeIn)
        sources = {Path(name).name: data for name, data in ctx.input_files.items()}
        return await self._document(
            WRITE_CC, write_prompt(payload.task, sorted(sources)), "document.md",
            ctx, sources)

    async def _document(self, job_type: str, prompt: str, expected: str,
                        ctx: JobContext, sources: dict[str, bytes]) -> BaseModel:
        folder = Path(tempfile.mkdtemp(prefix="jarvis-cc-"))
        try:
            if sources:
                (folder / "sources").mkdir()
                for name, data in sources.items():
                    (folder / "sources" / name).write_bytes(data)
            result, report = await self._run(job_type, prompt, folder, ctx, 840)
            if result is None:
                return ClaudeCodeOut(summary=_OUT_OF_USAGE, completed=False, fallback=True,
                                     plan=self._reading(ctx))
            document = folder / expected
            if not document.is_file() or not document.read_text(errors="replace").strip():
                raise RuntimeError(f"Claude Code finished without writing {expected}")
            markdown = document.read_text(errors="replace")
            filename = _filename_for(markdown, ctx.job_id, expected)
            await ctx.write_artifact(filename, "text/markdown", markdown.encode("utf-8"))
            return ClaudeCodeOut(
                summary=str(report.get("summary") or markdown[:500])[:600],
                report=result.text,
                filename=filename,
                completed=bool(report.get("completed", True)),
                cost_usd=result.cost_usd,
                plan=self._reading(ctx),
            )
        finally:
            self._plan.pop(ctx.job_id, None)
            shutil.rmtree(folder, ignore_errors=True)

    async def _deliver(self, root: Path, paths: list[Any], ctx: JobContext) -> list[str]:
        """Send the files Claude Code asked to deliver - only ones inside
        the run folder, only a few, only reasonably sized."""
        sent: list[str] = []
        base = root.resolve()
        for raw in paths[:_MAX_DELIVERIES]:
            target = (root / str(raw)).resolve()
            if not target.is_relative_to(base) or not target.is_file():
                continue
            if target.stat().st_size > _MAX_DELIVERY_BYTES:
                continue
            await ctx.write_artifact(target.name, _mime(target.name), target.read_bytes())
            sent.append(target.name)
        return sent


def _filename_for(markdown: str, job_id: str, fallback: str) -> str:
    for line in markdown.splitlines():
        if line.startswith("# "):
            slug = re.sub(r"[^a-z0-9]+", "-", line[2:].strip().lower()).strip("-")[:60]
            if slug:
                return f"{slug}.md"
    return f"{Path(fallback).stem}-{job_id[-6:].lower()}.md"


def _mime(filename: str) -> str:
    return {
        ".png": "image/png", ".jpg": "image/jpeg", ".svg": "image/svg+xml",
        ".csv": "text/csv", ".json": "application/json", ".md": "text/markdown",
        ".txt": "text/plain", ".py": "text/x-python", ".pdf": "application/pdf",
        ".html": "text/html",
    }.get(Path(filename).suffix.lower(), "application/octet-stream")


def register_claude_jobs(
    registry: JobTypeRegistry,
    claude_bin: str,
    workspace: Path,
    capabilities: list[str],
    *,
    core_url: str = "ws://127.0.0.1:8321/ws/worker",
) -> bool:
    """Register the handlers if this machine can run them. The Core only
    routes here when the worker advertises "claude-code" (the Mac) or
    "claude-plan" (the server's runner), so the tag and the handlers must
    agree - a mismatch is logged."""
    tags = [tag for tag in (CLAUDE_CODE, PLAN) if tag in capabilities]
    if not tags:
        return False
    if shutil.which(claude_bin) is None:
        log.warning("claude-code advertised but the claude CLI is not on PATH - "
                    "remove the tag or set JARVIS_CLAUDE_BIN", extra={"claude_bin": claude_bin})
        return False
    jobs = ClaudeJobs(HeadlessClaude(claude_bin), workspace, core_url=core_url)
    for job_type, handler, timeout_s in (
        (CODE_CC, jobs.code, 1800),
        (RESEARCH_CC, jobs.research, 900),
        (WRITE_CC, jobs.write, 900),
    ):
        # requires is what the Core set on the job; [tag] here only
        # describes the handler to this worker's registry.
        registry.register(JobTypeSpec(
            type=job_type, input_model=ClaudeCodeIn, output_model=ClaudeCodeOut,
            execution="idempotent", requires=[tags[0]],
            timeout_s=timeout_s, handler=handler,
        ))
    if PLAN in tags:
        registry.register(JobTypeSpec(
            type=HUD_CC, input_model=HudCcIn, output_model=HudCcOut,
            execution="idempotent", requires=[PLAN], timeout_s=300, handler=jobs.hud,
        ))
    log.info("claude code jobs registered", extra={"workspace": str(workspace),
                                                   "as": ",".join(tags)})
    return True
