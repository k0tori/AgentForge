from __future__ import annotations

from typing import Literal

from pydantic import NonNegativeInt
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables.

    WARNING: Default DATABASE_URL and REDIS_URL use development credentials.
    Override via environment variables or .env file in production.
    """

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    # DeepSeek API (empty default allows tests to import without .env)
    DEEPSEEK_API_KEY: str = ""
    DEEPSEEK_BASE_URL: str = "https://api.deepseek.com"
    DEEPSEEK_MODEL: str = "deepseek-flash"
    DEEPSEEK_REASONING_EFFORT: Literal["", "low", "high", "max"] = ""
    TEMPERATURE: float = 0.1

    # Storage
    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/agentforge"
    REDIS_URL: str = "redis://localhost:6379"

    # Persistence is a *side channel*: when this is on, the PGE loop writes
    # task/sprint/contract/evaluation/trace rows to PostgreSQL, but a database
    # failure is logged and swallowed rather than failing the task.  The
    # integration tests turn it off so they need no live PostgreSQL.
    ENABLE_PERSISTENCE: bool = True
    # Retention for PostgreSQL side-channel records (trace/eval/sprint/...),
    # in days from the SQLite task row's terminal time. 0 (the default)
    # keeps them indefinitely. Expiry never touches the SQLite task row or
    # its bundles — only the side-channel copies become unavailable.
    PERSISTENCE_RETENTION_DAYS: float = 0.0

    # Application
    LOG_LEVEL: str = "INFO"
    TOY_REPO_PATH: str = "./toy-repo"
    TASK_DB_PATH: str = ".agentforge/tasks.sqlite"
    # Retention for result/origin bundles beside the task database, in days
    # from the task's terminal time (completed_at). 0 (the default) keeps
    # terminal bundles indefinitely — a completed task's bundle may be the
    # only copy of its result branch. Bundles with no task row at all are
    # unreachable either way and are always swept (see M19).
    RESULT_BUNDLE_RETENTION_DAYS: float = 0.0
    # Hard cap on the total size of result/origin bundles beside the task
    # database. 0 (the default) means no quota. When exceeded, whole tasks
    # are evicted oldest-terminal-first (both bundles together); bundles of
    # pending/running tasks are never evicted.
    RESULT_BUNDLE_MAX_TOTAL_BYTES: int = 0
    # Per-file cap for a single result/origin bundle. 0 disables it (the
    # hard 32 MiB export ceiling in result_branch still applies). Over-cap
    # payloads are refused at storage time; already-stored over-cap files
    # of terminal tasks are swept.
    RESULT_BUNDLE_MAX_FILE_BYTES: int = 0
    # Demo writer. Off unless a developer opts in. It is not the PGE path.
    DETERMINISTIC_EXECUTOR: bool = False

    # LLM-as-judge calibration (section 5.6). Empty path (the default) means
    # the check never runs. When set, each evaluation additionally re-scores
    # the JSONL samples at this path and records the drift report in state.
    # Every sample costs one evaluator LLM call, so this is strictly opt-in.
    CALIBRATION_SAMPLES_PATH: str = ""
    CALIBRATION_DRIFT_THRESHOLD: float = 15.0

    # Embedding
    EMBEDDING_MODEL: str = "all-MiniLM-L6-v2"
    EMBEDDING_DIM: int = 384
    # Blend names/paths and content when using a model suited to short phrases.
    EMBEDDING_USE_SYMBOLS: bool = False

    # Loop Controller
    MAX_SPRINT_RETRIES: int = 3
    MAX_ITERATIONS: int = 10
    TOKEN_BUDGET: int = 150_000
    # Across all roles, retries and sprints. Usage arrives after a response.
    # Zero leaves the existing per-attempt budget as the only token limit.
    TASK_TOKEN_BUDGET: NonNegativeInt = 0
    TIMEOUT_SECONDS: int = 300
    LLM_TIMEOUT_SECONDS: float = 30
    RETRIEVAL_TIMEOUT_SECONDS: float = 20

    # Replan: how many times a stalled Generator may send the task back to the
    # Planner.  A replan resets retry_count, so the worst-case number of
    # Generator attempts is (MAX_REPLANS + 1) * (MAX_SPRINT_RETRIES + 1).
    # Keep this at 1 unless you are prepared to pay for that worst case.
    MAX_REPLANS: int = 1

    # API Security. Blank rejects protected routes. Compose injects the local
    # key; the image does not.
    API_KEY: str = ""

    # Execution sandbox. "docker" refuses to run generated code when Docker is down.
    # "host" is an explicit local-development opt-in and runs pytest/ruff in this process.
    SANDBOX_MODE: str = "docker"
    SANDBOX_IMAGE: str = "agentforge-sandbox:latest"
    # One file per SANDBOX_EXECUTOR_ID. The executor container mounts a volume
    # here. The API does not. A relative path is refused so the pin cannot land
    # in the API working directory.
    SANDBOX_IMAGE_PIN_DIR: str = "/var/lib/agentforge/image-pins"
    # One process only. Leave this unset on ordinary restarts and in Compose.
    # True re-resolves SANDBOX_IMAGE and overwrites this installation's pin.
    SANDBOX_IMAGE_PIN_REFRESH: bool = False
    SANDBOX_MEMORY: str = "512m"
    SANDBOX_CPUS: str = "1"
    SANDBOX_PIDS_LIMIT: int = 128
    # The API talks to the executor over this socket. It does not receive the Docker socket.
    # Stable installation id. Empty means the executor refuses to start.
    # It is not chosen by the API and is not regenerated on each process start.
    SANDBOX_EXECUTOR_ID: str = ""
    SANDBOX_EXECUTOR_SOCK: str = "/run/agentforge/executor.sock"
    SANDBOX_WORKSPACE_ROOT: str = "/var/lib/agentforge/workspaces"
    SANDBOX_API_UID: int = 10002
    SANDBOX_API_GID: int = 10002
    SANDBOX_RUN_UID: int = 10002
    SANDBOX_RUN_GID: int = 10002


settings = Settings()


def has_model_credential() -> bool:
    """True when a DeepSeek credential is **already** present.

    This only reads what is already configured. It never prompts, never writes
    a key anywhere, and never falls back to a different model. The real-model
    smoke gate and `require_pge_ready()` both use it so "there is no key" has
    exactly one definition.
    """
    return bool(settings.DEEPSEEK_API_KEY.strip())
