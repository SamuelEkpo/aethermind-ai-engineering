"""
Centralized application settings.

Uses pydantic-settings so every config value is typed, validated at startup,
and overridable via environment variables or a .env file. Never read
os.environ directly elsewhere in the codebase — import `settings` from here.
"""

from functools import lru_cache
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def normalize_database_url(url: str) -> str:
    """Rewrite a libpq-style Postgres URL so asyncpg accepts it.

    Hosted providers (e.g. Neon) hand out connection strings with libpq
    query parameters that asyncpg rejects as unexpected keyword arguments:

    - ``sslmode`` is renamed to asyncpg's ``ssl`` parameter. libpq and
      asyncpg accept the same mode values (disable/allow/prefer/require/
      verify-ca/verify-full), so the value carries over unchanged.
    - ``channel_binding`` has no asyncpg equivalent and is dropped.

    URLs without those parameters — including non-Postgres URLs such as
    the sqlite+aiosqlite URLs used in tests — are returned untouched.
    """
    parts = urlsplit(url)
    if not parts.query or not parts.scheme.startswith(("postgres", "postgresql")):
        return url
    params = parse_qsl(parts.query, keep_blank_values=True)
    if not any(name in ("sslmode", "channel_binding") for name, _ in params):
        return url
    rewritten: list[tuple[str, str]] = []
    for name, value in params:
        if name == "channel_binding":
            continue
        rewritten.append(("ssl" if name == "sslmode" else name, value))
    return urlunsplit(parts._replace(query=urlencode(rewritten)))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    # --- Application ---
    app_name: str = "AetherMind"
    app_env: Literal["development", "staging", "production"] = "development"
    app_debug: bool = True
    app_host: str = "0.0.0.0"
    app_port: int = 8000
    log_level: str = "INFO"

    # --- Security ---
    secret_key: str = "change-me-before-any-real-deployment"
    access_token_expire_minutes: int = 60

    # --- API protection (production) ---
    # Per-customer API keys for the /v1/* routes. Only SHA-256 hashes of keys
    # are configured — never the keys themselves — as a comma-separated list:
    #   AETHERMIND_API_KEY_HASHES=<sha256-hex>,<sha256-hex>
    # Generate a key + its hash with scripts/generate_api_key.py.
    # When the list is empty, API-key auth is DISABLED (local development
    # only): the app logs a loud startup warning and marks /v1 responses with
    # an "X-AetherMind-Auth: disabled" header. It never silently pretends
    # auth is on.
    api_key_hashes: str = Field(
        default="",
        validation_alias=AliasChoices("AETHERMIND_API_KEY_HASHES", "API_KEY_HASHES"),
    )

    # In-memory rate limiting for /v1/* (per API key, per client IP when no
    # key is presented). Single-instance only — see docs/production-readiness.md.
    rate_limit_enabled: bool = True
    rate_limit_requests: int = Field(default=100, ge=1)
    rate_limit_window_seconds: int = Field(default=60, ge=1)

    # Browser origins allowed to call the API (comma-separated). Empty means
    # no cross-origin browser access. Credentials are never allowed: auth is
    # via the X-API-Key header, not cookies, so a wildcard origin is refused.
    cors_allowed_origins: str = Field(
        default="",
        validation_alias=AliasChoices("AETHERMIND_CORS_ALLOWED_ORIGINS", "CORS_ALLOWED_ORIGINS"),
    )

    # --- Database ---
    database_url: str = "postgresql+asyncpg://aethermind:change-me@localhost:5432/aethermind"

    # --- Cache ---
    redis_url: str = "redis://localhost:6379/0"

    # --- MLflow ---
    mlflow_tracking_uri: str = "http://localhost:5000"

    # --- Code intelligence ---
    # Root directory the /v1/search endpoint indexes with RepoIndex (BM25).
    code_index_root: str = "."

    # --- Customer repository ingestion (market-sale MVP) ---
    # Authenticated customers submit a public https git URL; it is cloned
    # into an isolated per-API-key workspace under this root and indexed so
    # only that key can search it via /v1/search?repo_id=... See
    # apps/api/core/customer_repos.py for the SSRF/size/time protections.
    customer_workspace_root: str = "customer_workspaces"
    ingest_max_repo_bytes: int = Field(default=50 * 1024 * 1024, ge=1024)
    ingest_clone_timeout_seconds: int = Field(default=120, ge=1, le=600)

    # --- Model ---
    model_checkpoint_dir: str = "training/checkpoints"
    tokenizer_vocab_size: int = 32000
    device: Literal["cpu", "cuda", "mps"] = "cpu"

    # --- Optional external (open-weight) model, OpenAI-compatible endpoint ---
    # Disabled unless both base URL and model name are set. Requests only reach
    # it when a caller names it explicitly or external_fallback is enabled, so
    # private code is not sent off-box by default.
    external_llm_base_url: str | None = None
    external_llm_model: str | None = None
    external_llm_api_key: str | None = None
    external_llm_timeout: float = 30.0
    external_fallback: bool = False

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    @property
    def api_key_hash_set(self) -> frozenset[str]:
        """Configured SHA-256 API-key hashes, normalised to lowercase hex."""
        return frozenset(
            part.strip().lower() for part in self.api_key_hashes.split(",") if part.strip()
        )

    @property
    def api_auth_enabled(self) -> bool:
        return bool(self.api_key_hash_set)

    @property
    def cors_origin_list(self) -> list[str]:
        return [part.strip() for part in self.cors_allowed_origins.split(",") if part.strip()]


@lru_cache
def get_settings() -> Settings:
    """Cached settings instance — safe to call repeatedly (e.g. as a FastAPI dependency)."""
    return Settings()


settings = get_settings()
