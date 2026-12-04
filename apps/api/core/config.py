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

    # --- Monthly quota enforcement (final stage) ---
    # Per-API-key monthly counters for searches and generations, enforced in
    # code against the settled pricing tiers (docs/market-sale.md §2). See
    # apps/api/core/quota.py for the tier table. Counters persist in Postgres
    # when a database is configured (apps/api/core/persistence.py), with an
    # in-memory fallback for local development.
    quota_enabled: bool = True
    # Tier mapping, comma-separated `key_id:tier` pairs, where key_id is the
    # short id the auth middleware derives from a key's hash (first 12 hex
    # chars — non-secret, safe for env config; a full 64-char hash is also
    # accepted and truncated). Tiers: trial | starter | pro | custom | admin.
    # Example: AETHERMIND_API_KEY_TIERS=ab12cd34ef56:pro,998877665544:starter
    api_key_tiers: str = Field(
        default="",
        validation_alias=AliasChoices("AETHERMIND_API_KEY_TIERS", "API_KEY_TIERS"),
    )
    # Tier applied to any authenticated key with no explicit mapping.
    quota_default_tier: str = "trial"
    # "Custom" tier allowances are negotiated per customer; these are the
    # generous defaults applied until a per-customer mapping says otherwise.
    quota_custom_searches: int = Field(default=100_000, ge=1)
    quota_custom_generations: int = Field(default=10_000, ge=1)

    # --- Customer accounts (login) ---
    # Customers register with email + password and sign in for a short-lived
    # JWT (HS256, signed with SECRET_KEY above; lifetime from
    # ACCESS_TOKEN_EXPIRE_MINUTES). Passwords are bcrypt-hashed; user API
    # keys are stored as SHA-256 hashes only, exactly like env keys.
    # Login/register get a stricter dedicated rate limit on top of the
    # general /v1 limiter (per client IP + email, in-memory — the same
    # single-instance caveat as the general limiter).
    auth_rate_limit_enabled: bool = True
    auth_rate_limit_attempts: int = Field(default=10, ge=1)
    auth_rate_limit_window_seconds: int = Field(default=900, ge=1)
    # Password-reset tokens are admin-issued (no email provider is
    # configured — see docs/customer-accounts.md); this is their lifetime.
    password_reset_token_expire_minutes: int = Field(default=60, ge=1)

    # --- Social login (OAuth 2.0 / OIDC) ---
    # A provider is enabled ONLY when its client id + secret are set —
    # the login page asks GET /v1/auth/providers and renders buttons
    # solely for enabled providers (no dead buttons). Credentials are
    # created by Samuel in each provider's console; see
    # docs/oauth-setup.md for the exact steps and redirect URIs.
    google_client_id: str = Field(default="", validation_alias=AliasChoices("GOOGLE_CLIENT_ID"))
    google_client_secret: str = Field(
        default="", validation_alias=AliasChoices("GOOGLE_CLIENT_SECRET")
    )
    github_client_id: str = Field(default="", validation_alias=AliasChoices("GITHUB_CLIENT_ID"))
    github_client_secret: str = Field(
        default="", validation_alias=AliasChoices("GITHUB_CLIENT_SECRET")
    )
    # Apple: client id is the Services ID; the client secret is an ES256
    # JWT the API signs per-request with the .p8 key (contents via env,
    # never a file path — Render has no persistent disk for it).
    apple_client_id: str = Field(default="", validation_alias=AliasChoices("APPLE_CLIENT_ID"))
    apple_team_id: str = Field(default="", validation_alias=AliasChoices("APPLE_TEAM_ID"))
    apple_key_id: str = Field(default="", validation_alias=AliasChoices("APPLE_KEY_ID"))
    apple_private_key: str = Field(default="", validation_alias=AliasChoices("APPLE_PRIVATE_KEY"))
    # Public base URLs used to build OAuth redirect URIs (must match
    # what is registered in each provider console EXACTLY) and the
    # post-login browser redirect back to the site.
    api_public_base_url: str = Field(
        default="https://aethermind-api-5xm2.onrender.com",
        validation_alias=AliasChoices("API_PUBLIC_BASE_URL"),
    )
    site_public_base_url: str = Field(
        default="https://aethermind-site.onrender.com",
        validation_alias=AliasChoices("SITE_PUBLIC_BASE_URL"),
    )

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

    @property
    def oauth_enabled_providers(self) -> list[str]:
        """Social-login providers with complete credentials configured."""
        enabled: list[str] = []
        if self.google_client_id and self.google_client_secret:
            enabled.append("google")
        if self.github_client_id and self.github_client_secret:
            enabled.append("github")
        if (
            self.apple_client_id
            and self.apple_team_id
            and self.apple_key_id
            and self.apple_private_key
        ):
            enabled.append("apple")
        return enabled

    @property
    def api_key_tier_map(self) -> dict[str, str]:
        """Parsed AETHERMIND_API_KEY_TIERS: short key id -> tier name."""
        mapping: dict[str, str] = {}
        for part in self.api_key_tiers.split(","):
            part = part.strip()
            if not part or ":" not in part:
                continue
            key_id, tier = part.split(":", 1)
            mapping[key_id.strip().lower()[:12]] = tier.strip().lower()
        return mapping


@lru_cache
def get_settings() -> Settings:
    """Cached settings instance — safe to call repeatedly (e.g. as a FastAPI dependency)."""
    return Settings()


settings = get_settings()
