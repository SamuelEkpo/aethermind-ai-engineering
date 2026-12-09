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


# The placeholder the session secret ships with. It is public knowledge
# (it is right here in the repository), so a production deployment must
# never run with it: anyone who can read this file could otherwise mint
# session JWTs for any customer. ``create_app`` refuses to boot in
# production with this value or a too-short secret — see
# :func:`production_secret_error` (audit finding H-1).
DEFAULT_SECRET_KEY = "change-me-before-any-real-deployment"
SECRET_KEY_MIN_LENGTH = 32


def production_secret_error(secret_key: str) -> str | None:
    """Why ``secret_key`` is unacceptable in production, or None if fine."""
    if not secret_key or secret_key == DEFAULT_SECRET_KEY:
        return "SECRET_KEY is unset or still the public placeholder default"
    if len(secret_key) < SECRET_KEY_MIN_LENGTH:
        return f"SECRET_KEY is shorter than the {SECRET_KEY_MIN_LENGTH}-character minimum"
    return None


def production_debug_error(app_debug: bool) -> str | None:
    """Why the debug flag is unacceptable in production, or None if fine."""
    if app_debug:
        return (
            "APP_DEBUG is on: Starlette debug mode would return full "
            "tracebacks (source lines, local variables) to API callers"
        )
    return None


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
    # Starlette debug mode returns full tracebacks for unhandled
    # exceptions. It defaults OFF (audit finding: it used to default
    # on) and create_app refuses to boot with it on in production —
    # see production_debug_error below.
    app_debug: bool = False
    app_host: str = "0.0.0.0"
    app_port: int = 8000
    log_level: str = "INFO"

    # --- Security ---
    # Signs customer session JWTs, TOTP challenges and OAuth state. In
    # production the app refuses to boot with the placeholder default
    # or a value under SECRET_KEY_MIN_LENGTH chars (see the guard in
    # apps/api/main.py create_app and production_secret_error above).
    secret_key: str = DEFAULT_SECRET_KEY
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

    # --- Persistence DDL (Phase 1, Technical Spec V3 §4) ---
    # "ensure" (default): the legacy create_all path keeps the schema
    # present, Phase 1 tables included. "migrations": DDL is owned by
    # Alembic; the app creates nothing. Flipping production to
    # "migrations" is an operator step that follows the documented
    # stamp (docs/deployment.md) — never an automatic boot action.
    persistence_ddl_mode: Literal["ensure", "migrations"] = "ensure"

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
    # Per-tier entitlement counts promised by the pricing page and now
    # enforced in code (audit finding H-2, see apps/api/core/quota.py):
    # repos per customer bucket — trial 1, starter 1, pro 5; API keys
    # per account — trial 1, starter 1, pro 3; admin unlimited. The
    # "custom" tier is negotiated per customer ("tailored" in the site
    # copy); these generous defaults apply until a per-customer
    # arrangement replaces them.
    quota_custom_repos: int = Field(default=25, ge=1)
    quota_custom_keys: int = Field(default=10, ge=1)
    # Free-trial lifetime (audit finding M-1): a trial account's keys
    # stop passing quota checks this many days after registration,
    # until the account upgrades to a paid tier. Env-configured keys
    # and paid/admin tiers are never trial-expired.
    trial_duration_days: int = Field(default=14, ge=1)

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

    # --- Email (Brevo HTTPS API) ---
    # Email verification + password recovery transport. The provider
    # is "configured" iff BOTH values are present; with either missing
    # the flows degrade to today's behaviour (no login gate, accounts
    # effectively verified, reset requests answered generically with
    # nothing sent). Render's free tier blocks SMTP, so delivery is
    # the Brevo HTTPS API only (apps/api/core/email.py).
    brevo_api_key: str = Field(default="", validation_alias=AliasChoices("BREVO_API_KEY"))
    brevo_sender: str = Field(default="", validation_alias=AliasChoices("BREVO_SENDER"))

    @property
    def email_provider_configured(self) -> bool:
        return bool(self.brevo_api_key.strip() and self.brevo_sender.strip())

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

    # --- Coding agent (POST /v1/agent/run) ---
    # The agent plans a coding task against a customer's own ingested
    # repo, retrieves code with the repo's BM25 index, and proposes
    # unified-diff patches for human review. It never writes to the
    # customer's repository, and it executes code only inside the
    # sandbox boundary described in the build-step settings below.
    # Every LLM call it
    # makes is charged 1:1 against the caller's monthly *generation*
    # quota (see apps/api/core/agent.py and docs/agent.md).
    # ECONOMY MATTERS: the production external provider is OpenRouter's
    # free tier, which allows roughly 50 generations/day account-wide,
    # so the caps below are deliberately tight. A default run costs at
    # most 1 (plan) + max_steps (act) + 1 (review) = 7 LLM calls.
    agent_enabled: bool = True
    agent_max_steps_default: int = Field(default=5, ge=1, le=10)
    agent_max_steps_cap: int = Field(default=10, ge=1, le=10)
    agent_max_llm_calls: int = Field(default=12, ge=1, le=50)
    agent_chunks_per_step: int = Field(default=5, ge=1, le=20)
    agent_max_new_tokens: int = Field(default=1200, ge=64, le=4096)

    # --- Agent build step ---
    # After proposing patches, the agent can apply them to an isolated
    # copy of the repo and run the project's build/tests (see
    # apps/api/core/build_runner.py and docs/agent.md for the honest
    # sandboxing story). Hard timeouts bound every command; a failed
    # build gets exactly one LLM fix round.
    agent_build_enabled: bool = True
    agent_build_timeout_seconds: int = Field(default=120, ge=10, le=600)
    agent_build_install_timeout_seconds: int = Field(default=180, ge=10, le=900)

    # --- Agent build sandbox (audit finding C-1) ---
    # Customer build code is untrusted: it runs ONLY inside the sandbox
    # provider selected here (apps/api/core/sandbox.py), never in the
    # API process's own context. If the provider is unavailable the
    # build reports "sandbox_unavailable" and nothing executes.
    #   local   — namespaces + dedicated uid + rlimits on this host
    #             (default; no account or extra service needed).
    #   service — delegate to the dedicated build service
    #             (apps/build_service), whose environment contains no
    #             platform secrets at all. Needs the two settings below.
    #   e2b     — E2B Firecracker microVMs. Needs E2B_API_KEY (Samuel's
    #             E2B account) and the optional `e2b` SDK installed.
    # See docs/sandboxed-builds.md for the comparison and residuals.
    agent_build_sandbox: str = Field(
        default="local",
        pattern="^(local|service|e2b)$",
        validation_alias=AliasChoices("AGENT_BUILD_SANDBOX"),
    )
    agent_build_service_url: str = Field(
        default="", validation_alias=AliasChoices("AGENT_BUILD_SERVICE_URL")
    )
    agent_build_service_token: str = Field(
        default="", validation_alias=AliasChoices("AGENT_BUILD_SERVICE_TOKEN")
    )
    e2b_api_key: str = Field(default="", validation_alias=AliasChoices("E2B_API_KEY"))
    agent_build_e2b_template: str = Field(
        default="base", validation_alias=AliasChoices("AGENT_BUILD_E2B_TEMPLATE")
    )
    # Local-sandbox resource limits (per build).
    agent_build_max_processes: int = Field(default=256, ge=16, le=4096)
    agent_build_max_file_size_mb: int = Field(default=64, ge=1, le=1024)
    agent_build_memory_mb: int = Field(default=4096, ge=0, le=65536)

    # --- GitHub connection (repo access, distinct from social login) ---
    # "Connect GitHub" is an OAuth App flow with `repo` scope, separate
    # from the GitHub *social login* app above: the social app must
    # never hold repo access. The resulting access token is stored
    # server-side only (user store), is never returned to the frontend,
    # and is used solely to list and clone that customer's own repos.
    # Enabled only when both vars are set; see docs/private-repos.md.
    github_connect_client_id: str = Field(
        default="", validation_alias=AliasChoices("GITHUB_CONNECT_CLIENT_ID")
    )
    github_connect_client_secret: str = Field(
        default="", validation_alias=AliasChoices("GITHUB_CONNECT_CLIENT_SECRET")
    )

    # --- Billing: Paddle (ACTIVE provider; Samuel's 2026-12-04 switch) ---
    # Paddle Billing is the current provider: merchant of record for
    # global SaaS — Paddle runs the checkout (Paddle.js overlay),
    # holds the subscription, and handles tax. Configured only when
    # the API key, the notification (webhook) secret, the client-side
    # token AND both price ids are set; otherwise billing reports
    # "not configured" honestly and no charge path exists. Sandbox
    # first (PADDLE_ENVIRONMENT=sandbox); production needs Paddle's
    # business/domain verification. See docs/payments-setup.md.
    paddle_api_key: str = Field(default="", validation_alias=AliasChoices("PADDLE_API_KEY"))
    paddle_notification_secret: str = Field(
        default="", validation_alias=AliasChoices("PADDLE_NOTIFICATION_SECRET")
    )
    paddle_client_token: str = Field(
        default="", validation_alias=AliasChoices("PADDLE_CLIENT_TOKEN")
    )
    paddle_environment: str = Field(
        default="sandbox", validation_alias=AliasChoices("PADDLE_ENVIRONMENT")
    )
    paddle_price_starter: str = Field(
        default="", validation_alias=AliasChoices("PADDLE_PRICE_STARTER")
    )
    paddle_price_pro: str = Field(default="", validation_alias=AliasChoices("PADDLE_PRICE_PRO"))

    # --- Billing: Paystack (DORMANT — legacy provider, kept not deleted) ---
    # Env-gated exactly like Skyline's adapter: with no secret key set,
    # the billing endpoints report "not configured" and no charge path
    # exists. Use a TEST secret key (sk_test_...) for the test run —
    # see docs/payments-setup.md. Amounts are verified server-side
    # against the plan table on both the callback and the webhook, and
    # webhook processing is idempotent by transaction reference.
    paystack_secret_key: str = Field(
        default="", validation_alias=AliasChoices("PAYSTACK_SECRET_KEY")
    )
    # Billing master switch (Samuel, 2026-12-09): payments stay DOWN
    # until AetherMind has an audience. Default closed — every
    # checkout endpoint refuses with billing_not_open and the plans
    # response reports nothing purchasable, whatever provider keys
    # are configured. Opening billing later is this one flag (plus
    # the provider configuration), no code change.
    billing_open: bool = Field(
        default=False, validation_alias=AliasChoices("AETHERMIND_BILLING_OPEN")
    )
    paystack_base_url: str = Field(
        default="https://api.paystack.co", validation_alias=AliasChoices("PAYSTACK_BASE_URL")
    )
    # Google Pay inside Paystack's hosted checkout: Paystack supports
    # Google Pay (NG/KE/GH/ZA businesses, Visa/Mastercard) once the
    # channel is enabled in the Paystack Dashboard — it runs on
    # Paystack's own Google merchant profile, so no Google Console
    # setup is needed for this route. Set this flag AFTER enabling the
    # channel there, and checkout initialisation will offer
    # google_pay alongside card. See docs/payments-setup.md.
    paystack_google_pay_channel: bool = Field(
        default=False, validation_alias=AliasChoices("PAYSTACK_GOOGLE_PAY_CHANNEL")
    )

    # --- Billing: Google Pay (via a supporting processor) ---
    # Google Pay itself never charges a card: it tokenises through a
    # payment processor. Paystack does not process Google Pay tokens,
    # so the processor here is Stripe (GOOGLE_PAY_PROCESSOR=stripe).
    # The web button runs in TEST environment until a production
    # merchant setup exists; the server charge path exists only when a
    # processor + its secret key are configured, and reports
    # not-configured honestly otherwise. See docs/payments-setup.md.
    google_pay_enabled: bool = Field(
        default=False, validation_alias=AliasChoices("GOOGLE_PAY_ENABLED")
    )
    google_pay_environment: str = Field(
        default="TEST", validation_alias=AliasChoices("GOOGLE_PAY_ENVIRONMENT")
    )
    google_pay_merchant_name: str = Field(
        default="AetherMind", validation_alias=AliasChoices("GOOGLE_PAY_MERCHANT_NAME")
    )
    google_pay_processor: str = Field(
        default="", validation_alias=AliasChoices("GOOGLE_PAY_PROCESSOR")
    )
    stripe_secret_key: str = Field(default="", validation_alias=AliasChoices("STRIPE_SECRET_KEY"))
    stripe_publishable_key: str = Field(
        default="", validation_alias=AliasChoices("STRIPE_PUBLISHABLE_KEY")
    )
    stripe_base_url: str = Field(
        default="https://api.stripe.com", validation_alias=AliasChoices("STRIPE_BASE_URL")
    )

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
    # 90s (raised from 30s on 2026-12-09): free-tier reasoning models
    # routinely take >30s on planner-sized completions; a 30s budget
    # made every planning call a timeout. Deployments may still
    # override via EXTERNAL_LLM_TIMEOUT.
    external_llm_timeout: float = 90.0
    external_fallback: bool = False

    # --- Direct provider adapters (MMIS-003) ---
    # Gemini (MT6): Google's Generative Language API on the AI Studio
    # free tier. The adapter registers only when a key is configured;
    # with no key the Gemini models simply do not exist at runtime and
    # nothing else changes. The key lives in the environment only —
    # never in the registry or any database field (Rev 3.0 §5).
    gemini_api_key: str | None = None
    # Gemini gets its own timeout budget rather than borrowing the
    # external (OpenRouter) one: on the free tier, gemini-3.8-flash
    # consistently failed to answer within the 30s external budget in
    # production (four timed-out calls, 2026-12-09) while
    # gemini-3.5-flash-lite answered in seconds on the same key — the
    # flagship model is slow/queued on that tier, not unreachable.
    gemini_timeout: float = 120.0

    # Groq (MMIS-003): GroqCloud's OpenAI-compatible endpoint on the
    # free plan — a genuine $0 tier (no card, per-model rate limits).
    # Same rule as Gemini: the adapter registers only when a key is
    # configured; the key lives in the environment only.
    groq_api_key: str | None = None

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
    def github_connect_enabled(self) -> bool:
        """Connect-GitHub OAuth app fully configured (id + secret)."""
        return bool(self.github_connect_client_id and self.github_connect_client_secret)

    @property
    def paddle_base_url(self) -> str:
        if self.paddle_environment == "production":
            return "https://api.paddle.com"
        return "https://sandbox-api.paddle.com"

    @property
    def paddle_configured(self) -> bool:
        """Paddle can take a payment AND verify its webhooks.

        The two price ids must be DISTINCT: if an operator pastes the
        same id into both, plan mapping collapses (every purchase
        resolves to the first match) — reporting "not configured" is
        the honest failure for that misconfiguration.
        """
        return bool(
            self.paddle_api_key
            and self.paddle_notification_secret
            and self.paddle_client_token
            and self.paddle_price_starter
            and self.paddle_price_pro
            and self.paddle_price_starter != self.paddle_price_pro
        )

    @property
    def paystack_configured(self) -> bool:
        return bool(self.paystack_secret_key)

    @property
    def active_payment_provider(self) -> str | None:
        """The provider new checkouts use. Paddle wins when configured
        (Samuel's switch); Paystack is only the dormant fallback."""
        if self.paddle_configured:
            return "paddle"
        if self.paystack_configured:
            return "paystack"
        return None

    @property
    def google_pay_processor_configured(self) -> bool:
        """A processor that can actually charge a Google Pay token."""
        if self.google_pay_processor == "stripe":
            return bool(self.stripe_secret_key and self.stripe_publishable_key)
        return False

    @property
    def google_pay_available(self) -> bool:
        """Google Pay button may be offered (processor can charge tokens)."""
        return self.google_pay_enabled and self.google_pay_processor_configured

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
