# =============================================================================
# src/jarvis/common/settings.py - typed configuration for every process role
# =============================================================================
#
# All configuration enters the system through this module, from environment
# variables / .env, prefixed JARVIS_ (see .env.example for the reference).
#
# Design constraints:
#   - Validation at the boundary: a bad or missing value stops boot with a
#     precise error. No component ever sees unvalidated config.
#   - common/ has no I/O side effects: importing this module must not touch
#     the filesystem. Directory creation is an explicit method the entry
#     point calls during boot.
#   - Derived paths (db, artifacts) are properties, not fields: the layout
#     of the data directory is a contract that backups depend on, not a
#     per-deployment choice.
#   - Secrets are SecretStr: printing or logging settings can never leak
#     them; code must explicitly call .get_secret_value() at the one place
#     the secret is used.
# =============================================================================

from __future__ import annotations

from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class CommonSettings(BaseSettings):
    """Configuration shared by every process role (Core, worker, tools)."""

    model_config = SettingsConfigDict(
        env_prefix="JARVIS_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Root of ALL persistent state for this deployment.
    data_dir: Path = Path("./data")

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # Owner's IANA timezone. Storage is UTC everywhere; this is for
    # owner-facing rendering and scheduling.
    owner_timezone: str = "Asia/Kolkata"

    @field_validator("owner_timezone")
    @classmethod
    def _timezone_must_exist(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except Exception:
            raise ValueError(
                f"JARVIS_OWNER_TIMEZONE={v!r} is not a valid IANA timezone "
                f"(expected something like 'Asia/Kolkata')"
            )
        return v

    @property
    def tz(self) -> ZoneInfo:
        """The owner's timezone as a usable object."""
        return ZoneInfo(self.owner_timezone)


class CoreSettings(CommonSettings):
    """Settings for the Core daemon (`python -m jarvis.core`)."""

    # -- LLM provider --------------------------------------------------------

    # Optional AT BOOT on purpose: a missing key must stop model calls with
    # a clear error, never stop the daemon itself.
    anthropic_api_key: SecretStr | None = None

    # Tier -> model mapping; changing models is a config edit + restart.
    model_reasoner: str = "claude-sonnet-4-6"
    model_utility: str = "claude-haiku-4-5"

    # -- Embeddings ----------------------------------------------------------

    # Which provider computes embeddings. "none" (or a misconfigured
    # provider) means memory falls back to keyword-only rather than
    # failing - degraded memory beats no daemon.
    embedder_provider: Literal["ollama", "voyage", "none"] = "ollama"

    # Interpreted by the selected provider: an Ollama model name, or a
    # Voyage model name.
    model_embedder: str = "nomic-embed-text"

    # -- Voice ---------------------------------------------------------------

    # Groq, for speech to text. Their hosted Whisper is typically faster
    # than running it locally and costs little. Absent means voice input
    # is off; typing is unaffected.
    groq_api_key: SecretStr | None = None
    model_transcriber: str = "whisper-large-v3-turbo"

    # The language voice notes are transcribed as. "en" covers English
    # and Hinglish (Hindi in Roman letters). Empty lets Whisper detect
    # it, which mislabels short clips in an Indian accent as Arabic or
    # Gujarati.
    transcribe_language: str = "en"

    # Speech out: kokoro | groq | none
    #   kokoro - local, free, private. Needs the model files below.
    #   groq   - Orpheus, hosted. Uses the same key as transcription,
    #            and caps input at 200 characters per request.
    #   none   - replies stay text.
    tts_provider: str = "kokoro"

    # Voice name. Kokoro: am_michael, am_adam, af_bella, af_sarah,
    # bm_george. Groq Orpheus: troy, austin, daniel, autumn, diana,
    # hannah.
    tts_voice: str = "am_michael"

    # Only used when the provider is groq.
    tts_model: str = "canopylabs/orpheus-v1-english"

    # Where the Kokoro model files live. Downloaded once; the command
    # is in .env.example.
    kokoro_model_path: str = "~/.cache/jarvis/kokoro-v1.0.onnx"
    kokoro_voices_path: str = "~/.cache/jarvis/voices-v1.0.bin"

    # Local provider: where the Ollama server listens.
    ollama_base_url: str = "http://localhost:11434"

    # When nightly memory maintenance runs, as a cron expression in the
    # owner's timezone. Default 03:30 - late enough to catch the whole
    # day, early enough to be done before morning.
    sleep_cycle_cron: str = "30 3 * * *"

    # When the morning brief goes out, owner's timezone. Default 07:35:
    # just after quiet hours end (07:30), so it is not held back.
    brief_cron: str = "35 7 * * *"

    # The evening check-in: today's checklist, what is unlogged, and
    # tomorrow's list. Before quiet hours (22:30) so it is not held back.
    life_checkin_cron: str = "0 22 * * *"

    # -- Money (PLUTUS) ------------------------------------------------------

    # JARVIS's own mailbox, which the owner's Gmail forwards bank alerts
    # to. Empty user or password means no mailbox: nothing is read.
    money_imap_host: str = "imap.gmail.com"
    money_imap_user: str = ""
    money_imap_password: SecretStr = SecretStr("")      # a Gmail app password

    # How often to look for new alerts, in seconds.
    money_poll_s: int = 300

    # The watchdog. A payment below this (rupees) is never called unusual,
    # however odd it is for that payee - Rs 150 at a Rs 40 chai stall is
    # not worth a message. Above it, "unusual" is judged against his own
    # history: 3x what he usually pays that payee, or a large first payment.
    money_unusual_floor_rs: int = 500

    # Morning subscription check, and Sunday's weekly review (cron, local).
    money_daily_cron: str = "25 9 * * *"
    money_review_cron: str = "0 10 * * 0"

    # -- Health (HYGIEIA) -----------------------------------------------------

    # The 5 pm check-in (what is left for the day) and the Sunday review.
    health_checkin_cron: str = "0 17 * * *"
    health_review_cron: str = "30 10 * * 0"

    # -- the owner's Claude plan ----------------------------------------------
    # Heavy work runs on the owner's Claude subscription through Claude
    # Code. Past this share of a usage window, JARVIS asks before using
    # more; unanswered or refused, work goes to the API until the window
    # resets. At 100% it goes to the API without asking.
    plan_budget_pct: int = 70
    # How long that question waits for an answer.
    plan_question_minutes: int = 15

    # -- Backups -------------------------------------------------------------

    # When the nightly backup runs. After the sleep cycle, so the day's
    # consolidated memory is included rather than missed by an hour.
    backup_cron: str = "0 4 * * *"

    # How many days of local backups to keep.
    backup_retention_days: int = 7

    # Optional off-site command, run after each backup with {path}
    # replaced by the backup directory. Local copies protect against
    # mistakes; only this protects against a dead disk. Examples:
    #   rclone copy {path} remote:jarvis-backups/
    #   scp -r {path} user@vps:/backups/
    backup_command: str = ""

    # Hosted provider: only needed when embedder_provider is "voyage".
    voyage_api_key: SecretStr | None = None

    # -- Reels ---------------------------------------------------------------

    # Optional copy of the reel show bible on THIS machine. The brief
    # writer reads it when present; the full bible is used on the Mac
    # either way, where Claude Code writes the actual episode.
    reels_bible_path: str = ""

    # -- Gateway -------------------------------------------------------------

    gateway_host: str = "127.0.0.1"
    gateway_port: int = 8321

    # Shared bearer secret for all authed gateway routes. Empty means
    # "refuse all authed requests" - a forgotten token fails CLOSED, never
    # open.
    gateway_token: SecretStr = SecretStr("")

    # A second secret, for the Claude Code runner that lives on this same
    # server. It opens the worker socket and nothing else - not the web
    # client, not the data APIs - so the one process that runs model-
    # written commands never holds the key to everything. Empty: the
    # runner must use the gateway token, like the Mac.
    runner_token: SecretStr = SecretStr("")

    # -- Telegram ------------------------------------------------------------

    # Empty token = bridge does not start; Core runs without it.
    telegram_bot_token: SecretStr = SecretStr("")

    # The ONLY Telegram user the bot answers. 0 = unset; the bridge
    # refuses to start with a token but no owner (an open bot is worse
    # than no bot).
    telegram_owner_id: int = 0

    # -- Derived layout - properties, deliberately not fields ----------------

    @property
    def db_path(self) -> Path:
        return self.data_dir / "core.db"

    @property
    def artifacts_dir(self) -> Path:
        return self.data_dir / "artifacts"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"

    def ensure_data_dirs(self) -> None:
        """Create the on-disk layout if absent. Called explicitly by the
        Core's boot sequence - never as an import side effect."""
        for d in (self.data_dir, self.artifacts_dir, self.backups_dir):
            d.mkdir(parents=True, exist_ok=True)