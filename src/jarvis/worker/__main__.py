# =============================================================================
# src/jarvis/worker/__main__.py - entry point for `python -m jarvis.worker`
# =============================================================================
#
# Wiring only: settings, logging, job type registration, then run.
#
# Job types registered here are the ones THIS MACHINE can execute. The
# list stays deliberately dull for now - a browser subagent and a code
# sandbox arrive in later batches, once the plumbing beneath them has
# been watched working.
# =============================================================================

from __future__ import annotations

import asyncio
import logging
import sys

from pydantic import BaseModel, ConfigDict

from jarvis.common.log import get_logger, setup_logging
from jarvis.common.settings import CoreSettings
from jarvis.core.queue.registry import JobContext, JobTypeRegistry, JobTypeSpec
from jarvis.llm.layer import LLMLayer
from jarvis.worker.app import WorkerApp
from jarvis.worker.settings import WorkerSettings

# Importing the protocol registers its envelope kinds on this side too.
import jarvis.common.worker_protocol  # noqa: F401


class EchoIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str
    delay_s: int = 0


class EchoOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str
    ran_on: str


def build_registry(settings: WorkerSettings) -> JobTypeRegistry:
    """The job types this worker can run."""
    registry = JobTypeRegistry()

    async def echo(payload: BaseModel, ctx: JobContext) -> BaseModel:
        """A deliberately boring job: proves the whole machine turns -
        offer, accept, progress, artifact, result - with nothing at
        stake."""
        assert isinstance(payload, EchoIn)
        for second in range(payload.delay_s):
            await asyncio.sleep(1)
            await ctx.progress(f"working {second + 1}/{payload.delay_s}")
        await ctx.write_artifact(
            "echo.txt", "text/plain",
            f"{payload.message}\n\nproduced on {settings.worker_id}\n".encode(),
        )
        return EchoOut(
            summary=f"Echoed from {settings.worker_id}: {payload.message}",
            ran_on=settings.worker_id,
        )

    registry.register(JobTypeSpec(
        type="worker.echo",
        input_model=EchoIn,
        output_model=EchoOut,
        execution="idempotent",
        requires=["macos"],     # forces it off the Core and onto a worker
        timeout_s=120,
        handler=echo,
    ))

    # Reels need no model key on this side - Claude Code brings its own
    # login - so they register independently of the subagent jobs.
    if settings.reels_kit_dir.strip():
        from pathlib import Path

        from jarvis.worker.reels import ReelConfig, register_reel_jobs

        register_reel_jobs(
            registry,
            ReelConfig(
                kit_dir=Path(settings.reels_kit_dir).expanduser(),
                claude_bin=settings.claude_bin,
                draft_timeout_s=settings.reels_draft_timeout_s,
                render_timeout_s=settings.reels_render_timeout_s,
            ),
            settings.capabilities,
        )
    # The Claude Code shift: DAEDALUS, ATHENA and CALLIOPE on the owner's
    # subscription. Only when "claude-code" is in the capabilities - the
    # tag is what makes the Core route work here.
    from pathlib import Path as _Path

    from jarvis.worker.claude_jobs import register_claude_jobs

    register_claude_jobs(
        registry, settings.claude_bin,
        _Path(settings.workspace_dir).expanduser(), settings.capabilities,
        core_url=settings.core_url,
    )
    return registry


def main() -> None:
    setup_logging("INFO")
    log = get_logger("worker.main")

    try:
        settings = WorkerSettings()
        # Subagents on this worker think, so they need model access. The
        # API key comes from the same .env; traces log locally rather
        # than reaching across to the Core's database, which a worker
        # deliberately cannot touch.
        llm = LLMLayer(CoreSettings())
    except Exception:
        log.critical("configuration invalid - refusing to start", exc_info=True)
        sys.exit(1)

    if not llm.available:
        log.warning("no API key on this worker - subagent jobs will fail")

    logging.getLogger().setLevel(settings.log_level)
    app = WorkerApp(settings, build_registry(settings), llm=llm)
    asyncio.run(app.run())


if __name__ == "__main__":
    main()