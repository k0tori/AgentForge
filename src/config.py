from __future__ import annotations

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

    # Storage
    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/agentforge"
    REDIS_URL: str = "redis://localhost:6379"

    # Persistence is a *side channel*: when this is on, the PGE loop writes
    # task/sprint/contract/evaluation/trace rows to PostgreSQL, but a database
    # failure is logged and swallowed rather than failing the task.  The
    # integration tests turn it off so they need no live PostgreSQL.
    ENABLE_PERSISTENCE: bool = True

    # Application
    LOG_LEVEL: str = "INFO"
    TOY_REPO_PATH: str = "./toy-repo"

    # Embedding
    EMBEDDING_MODEL: str = "all-MiniLM-L6-v2"
    EMBEDDING_DIM: int = 384

    # Loop Controller
    MAX_SPRINT_RETRIES: int = 3
    MAX_ITERATIONS: int = 10
    TOKEN_BUDGET: int = 150_000
    TIMEOUT_SECONDS: int = 300

    # Replan: how many times a stalled Generator may send the task back to the
    # Planner.  A replan resets retry_count, so the worst-case number of
    # Generator attempts is (MAX_REPLANS + 1) * (MAX_SPRINT_RETRIES + 1).
    # Keep this at 1 unless you are prepared to pay for that worst case.
    MAX_REPLANS: int = 1

    # API Security (empty means no auth required in dev)
    API_KEY: str = ""


settings = Settings()
