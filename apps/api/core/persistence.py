"""Persistent store: customer repo registry + monthly usage counters.

Final-stage persistence for the two pieces of state that used to live
only in process memory:

- the **customer repository registry** (which API key ingested which
  public repo, plus the repo's serialised BM25 index), and
- the **monthly usage counters** behind quota enforcement
  (``apps/api/core/quota.py``).

Backends:

- :class:`DatabaseBackend` — SQLAlchemy (async engine) against the
  already-wired database (Neon Postgres in production). The index is
  stored as a JSON text column next to its registry row, so restoring
  after a restart needs **no re-clone and no network**: the index is
  rebuilt in memory from the stored payload. The cloned workspace on
  disk is only a cache.
- :class:`InMemoryBackend` — the fallback when no database is
  reachable (local development). State is per-process, exactly like
  the pre-final-stage behaviour, and that limitation is logged loudly
  at startup rather than hidden.

The route layer is synchronous (the generation backends are blocking
httpx clients), so :class:`StoreFacade` exposes a *sync* API. The
database backend owns a dedicated event-loop thread and creates its
async engine inside that loop (asyncpg connections are loop-bound);
calls from request threads are submitted with
``run_coroutine_threadsafe`` and bounded by a timeout.

Honest limits: counters and registry rows are written on a
best-effort basis — a failed write is logged, never raised into a
customer request that already succeeded. Single-instance assumption:
the in-memory backend is per-process, and the DB backend relies on
database upserts, so concurrent increments from multiple processes
against Postgres are atomic per row; the in-memory fallback is not
shared across processes.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Coroutine
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, TypeVar

import structlog
from packages.code_intelligence import RepoIndex
from sqlalchemy import (
    Column,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    select,
    update,
)

from apps.api.core import token_crypto
from apps.api.core.config import Settings, normalize_database_url

log = structlog.get_logger(__name__)

_T = TypeVar("_T")

_metadata = MetaData()

customer_repos_table = Table(
    "customer_repos",
    _metadata,
    Column("customer_id", String(64), primary_key=True),
    Column("repo_id", String(32), primary_key=True),
    Column("git_url", Text, nullable=False),
    Column("size_bytes", Integer, nullable=False, default=0),
    Column("files_indexed", Integer, nullable=False, default=0),
    Column("chunks", Integer, nullable=False, default=0),
    Column("index_json", Text, nullable=True),
    # How the repo entered the customer's bucket: "public" (anonymous
    # URL ingest) or "github" (Connect-GitHub ingest). Only "github"
    # repos are eligible for the agent's opt-in push-back-to-GitHub
    # flow (docs/agent.md). Added after the table first shipped, so
    # DatabaseBackend also runs an ensure-column step at startup for
    # databases created before this column existed.
    Column("source", String(16), nullable=False, default="public"),
    Column("updated_at", String(40), nullable=False, default=""),
)

api_usage_table = Table(
    "api_usage",
    _metadata,
    Column("customer_id", String(64), primary_key=True),
    Column("period", String(7), primary_key=True),
    Column("searches", Integer, nullable=False, default=0),
    Column("generations", Integer, nullable=False, default=0),
)

_USAGE_COLUMNS = {"search": "searches", "generation": "generations"}

# --- customer accounts (login feature) --------------------------------------
# Users sign up with email + password (bcrypt hash only — the plaintext
# password never reaches this layer) and mint their own API keys. User
# keys are stored by SHA-256 hash, exactly like env-configured keys, so
# the auth middleware can validate them through the same hash scheme.

users_table = Table(
    "users",
    _metadata,
    Column("id", String(36), primary_key=True),
    Column("email", String(320), unique=True, nullable=False),
    Column("password_hash", Text, nullable=False),
    Column("tier", String(16), nullable=False, default="trial"),
    Column("created_at", String(40), nullable=False, default=""),
    Column("is_active", Integer, nullable=False, default=1),
    # Email verification (v1 launch batch): DEFAULT 1 is the
    # grandfathering mechanism — every row that existed before this
    # column (and every row created without an explicit value) is
    # verified. Only registrations made while the email provider is
    # configured are inserted with 0. See _ensure_email_verified_column
    # for the ensure-mode ALTER that carries the same default.
    Column("email_verified", Integer, nullable=False, default=1),
)

user_api_keys_table = Table(
    "user_api_keys",
    _metadata,
    Column("key_hash", String(64), primary_key=True),
    Column("key_id", String(12), nullable=False),
    Column("user_id", String(36), nullable=False),
    Column("label", String(80), nullable=False, default=""),
    Column("created_at", String(40), nullable=False, default=""),
    Column("revoked_at", String(40), nullable=True),
)

password_reset_tokens_table = Table(
    "password_reset_tokens",
    _metadata,
    Column("token_hash", String(64), primary_key=True),
    Column("user_id", String(36), nullable=False),
    Column("expires_at", String(40), nullable=False),
    Column("used_at", String(40), nullable=True),
    Column("created_at", String(40), nullable=False, default=""),
)

# Email-verification tokens: same shape and rules as
# password_reset_tokens (SHA-256 hash only, single-use, expiry) — one
# coherent token machinery, two purposes, two tables so a token of
# one kind can never be spent as the other.
email_verification_tokens_table = Table(
    "email_verification_tokens",
    _metadata,
    Column("token_hash", String(64), primary_key=True),
    Column("user_id", String(36), nullable=False),
    Column("expires_at", String(40), nullable=False),
    Column("used_at", String(40), nullable=True),
    Column("created_at", String(40), nullable=False, default=""),
)

# Session invalidation: tokens issued before tokens_valid_after are
# rejected (logout-all / password change). One row per user, written
# only when the user invokes it — absence means "no invalidation".
user_session_state_table = Table(
    "user_session_state",
    _metadata,
    Column("user_id", String(36), primary_key=True),
    Column("tokens_valid_after", String(40), nullable=False),
)

# TOTP two-factor (RFC 6238): the shared secret, enablement, the last
# accepted time step (replay protection) and SHA-256 hashes of the
# single-use recovery codes (JSON list). See core/totp.py.
user_totp_table = Table(
    "user_totp",
    _metadata,
    Column("user_id", String(36), primary_key=True),
    Column("secret", String(64), nullable=False),
    Column("enabled", Integer, nullable=False, default=0),
    Column("last_step", Integer, nullable=False, default=-1),
    Column("recovery_hashes", Text, nullable=False, default="[]"),
    Column("created_at", String(40), nullable=False, default=""),
)


# "Connect GitHub" (repo access): one row per user holding the OAuth
# access token from the repo-scope connect flow. The token lives ONLY
# here, server-side; it is never returned by any endpoint. Distinct
# from oauth_identities (social login holds no repo access). Since the
# audit-update pass the stored value is Fernet-encrypted at rest (see
# core/token_crypto.py); legacy plaintext rows are migrated at boot
# by migrate_github_connection_tokens().
github_connections_table = Table(
    "github_connections",
    _metadata,
    Column("user_id", String(36), primary_key=True),
    Column("github_login", String(255), nullable=False, default=""),
    Column("access_token", Text, nullable=False),
    Column("scope", String(255), nullable=False, default=""),
    Column("connected_at", String(40), nullable=False, default=""),
)

# Agent push-back audit log: one row per opt-in "push to GitHub"
# attempt by the coding agent (docs/agent.md). Records WHO pushed
# WHAT where — user, repo, branch, PR URL — and the outcome. The
# GitHub access token is never written here (or anywhere but
# github_connections).
agent_push_log_table = Table(
    "agent_push_log",
    _metadata,
    Column("id", String(36), primary_key=True),
    Column("user_id", String(36), nullable=False),
    Column("customer_id", String(64), nullable=False, default=""),
    Column("repo_id", String(32), nullable=False, default=""),
    Column("repo_full_name", String(255), nullable=False, default=""),
    Column("branch", String(255), nullable=False, default=""),
    Column("pr_url", Text, nullable=True),
    Column("status", String(16), nullable=False, default="failed"),
    Column("reason", Text, nullable=False, default=""),
    Column("created_at", String(40), nullable=False, default=""),
)


@dataclass(frozen=True)
class AgentPushRecord:
    id: str
    user_id: str
    customer_id: str
    repo_id: str
    repo_full_name: str
    branch: str
    pr_url: str | None
    status: str  # created | failed
    reason: str
    created_at: str


# Billing transactions (Paystack / Google Pay via processor): one row
# per checkout attempt, keyed by the provider reference. The webhook
# and the callback both fulfil through the same idempotent path: a
# reference that is already "paid" is never processed twice.
payment_transactions_table = Table(
    "payment_transactions",
    _metadata,
    Column("reference", String(64), primary_key=True),
    Column("user_id", String(36), nullable=False),
    Column("provider", String(24), nullable=False),
    Column("plan", String(16), nullable=False),
    Column("amount_minor", Integer, nullable=False),
    Column("currency", String(8), nullable=False),
    Column("status", String(16), nullable=False, default="initialized"),
    Column("created_at", String(40), nullable=False, default=""),
    Column("paid_at", String(40), nullable=True),
)


# Per-user Paddle subscription state (audit R2): one row per Paddle
# subscription, keyed by the Paddle subscription id. Webhooks upsert
# these rows and the account tier is DERIVED from the user's current
# row — never written ad hoc by an event handler — so event ordering
# (last_event_at), period tracking and the period-end backstop have
# something durable to anchor to. Before this table existed the tier
# was mutated directly by each event, and a stale redelivery could
# resurrect a cancelled plan (see AUDIT-UPDATE-2026-12-04.md, R2).
user_subscriptions_table = Table(
    "user_subscriptions",
    _metadata,
    Column("subscription_id", String(64), primary_key=True),
    Column("user_id", String(36), nullable=False),
    Column("customer_id", String(64), nullable=False, default=""),
    Column("price_id", String(64), nullable=False, default=""),
    Column("product_id", String(64), nullable=True),
    Column("plan", String(16), nullable=False, default=""),
    Column("status", String(24), nullable=False, default=""),
    Column("current_period_start", String(40), nullable=True),
    Column("current_period_end", String(40), nullable=True),
    Column("cancel_at_period_end", Integer, nullable=False, default=0),
    Column("last_event_at", String(40), nullable=False, default=""),
    Column("created_at", String(40), nullable=False, default=""),
    Column("updated_at", String(40), nullable=False, default=""),
)


@dataclass(frozen=True)
class GitHubConnectionRecord:
    user_id: str
    github_login: str
    access_token: str
    scope: str
    connected_at: str


def _encrypt_connection(record: GitHubConnectionRecord) -> GitHubConnectionRecord:
    """The stored form of a connection: token encrypted at rest (H-2)."""
    return replace(record, access_token=token_crypto.encrypt_token(record.access_token))


def _decrypt_connection(record: GitHubConnectionRecord) -> GitHubConnectionRecord | None:
    """The usable form of a stored connection, or None when the stored
    token cannot be decrypted (encryption key rotated): the connection
    is unusable either way, so callers see "not connected" and the
    customer reconnects — loudly logged, never a crash."""
    try:
        return replace(record, access_token=token_crypto.decrypt_token(record.access_token))
    except token_crypto.TokenDecryptError:
        log.error("github_connection_token_undecryptable", user_id=record.user_id)
        return None


@dataclass(frozen=True)
class PaymentTransactionRecord:
    reference: str
    user_id: str
    provider: str
    plan: str
    amount_minor: int
    currency: str
    status: str  # initialized | paid | failed
    created_at: str
    paid_at: str | None


@dataclass(frozen=True)
class SubscriptionRecord:
    """One Paddle subscription's tracked lifecycle state (audit R2).

    ``status`` uses the local vocabulary — active, trialing, past_due,
    cancelled, paused (Paddle's ``canceled`` is normalised on ingest).
    ``plan`` is the tier the subscription's price maps to (starter /
    pro), or "" when the price is not one of ours. ``last_event_at``
    is the ``occurred_at`` of the newest webhook event applied to
    this subscription: events older than it are stale and ignored,
    which is what makes Paddle redeliveries and out-of-order
    deliveries safe.
    """

    subscription_id: str
    user_id: str
    customer_id: str
    price_id: str
    product_id: str | None
    plan: str
    status: str
    current_period_start: str | None
    current_period_end: str | None
    cancel_at_period_end: bool
    last_event_at: str
    created_at: str
    updated_at: str


def _subscription_from_row(row: Any) -> SubscriptionRecord:
    return SubscriptionRecord(
        subscription_id=str(row["subscription_id"]),
        user_id=str(row["user_id"]),
        customer_id=str(row["customer_id"]),
        price_id=str(row["price_id"]),
        product_id=str(row["product_id"]) if row["product_id"] else None,
        plan=str(row["plan"]),
        status=str(row["status"]),
        current_period_start=(
            str(row["current_period_start"]) if row["current_period_start"] else None
        ),
        current_period_end=str(row["current_period_end"]) if row["current_period_end"] else None,
        cancel_at_period_end=bool(row["cancel_at_period_end"]),
        last_event_at=str(row["last_event_at"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


@dataclass(frozen=True)
class TotpRecord:
    user_id: str
    secret: str
    enabled: bool
    last_step: int
    recovery_hashes: tuple[str, ...]
    created_at: str


# Social-login identities: one row per (provider, provider-side subject)
# linked to a user. Sign-in resolves identity -> user; first sign-in
# links by verified email or creates the account (see core/oauth.py).
oauth_identities_table = Table(
    "oauth_identities",
    _metadata,
    Column("provider", String(16), primary_key=True),
    Column("subject", String(255), primary_key=True),
    Column("user_id", String(36), nullable=False),
    Column("email", String(320), nullable=False, default=""),
    Column("created_at", String(40), nullable=False, default=""),
)


@dataclass(frozen=True)
class RepoRecord:
    customer_id: str
    repo_id: str
    git_url: str
    size_bytes: int
    files_indexed: int
    chunks: int
    index_json: str | None
    source: str = "public"  # public | github (Connect-GitHub ingest)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _ensure_model_registry_columns(sync_conn) -> None:  # type: ignore[no-untyped-def]
    """Add the MMIS-002 registry columns (migration 0007) to ``models``
    tables created before they existed.

    Same contract as ``_ensure_repo_source_column``: ``create_all``
    never alters an existing table, so ensure-mode databases from
    before 0007 would otherwise lack ``status`` / ``context_window`` /
    ``pricing_json`` / ``version`` and every registry read would fail.
    Idempotent: inspects first, alters only what is missing, and
    backfills ``status`` from the legacy ``enabled`` flag only when the
    column was just added. Fresh databases already have the columns.
    """
    from sqlalchemy import inspect as sa_inspect
    from sqlalchemy import text

    if "models" not in sa_inspect(sync_conn).get_table_names():
        return
    columns = {col["name"] for col in sa_inspect(sync_conn).get_columns("models")}
    additions = {
        "status": "ALTER TABLE models ADD COLUMN status VARCHAR(16) NOT NULL DEFAULT 'active'",
        "context_window": "ALTER TABLE models ADD COLUMN context_window INTEGER",
        "pricing_json": "ALTER TABLE models ADD COLUMN pricing_json TEXT",
        "version": "ALTER TABLE models ADD COLUMN version VARCHAR(64)",
    }
    added_status = False
    for name, ddl in additions.items():
        if name not in columns:
            sync_conn.execute(text(ddl))
            added_status = added_status or name == "status"
    if added_status:
        sync_conn.execute(text("UPDATE models SET status = 'disabled' WHERE enabled = 0"))


def _ensure_phase2_columns(sync_conn) -> None:  # type: ignore[no-untyped-def]
    """Add the Phase 2 columns (migration 0005) to ``tasks`` /
    ``file_changes`` tables created before they existed.

    Same contract as ``_ensure_model_registry_columns``: ``create_all``
    never alters an existing table, so an ensure-mode production
    database whose ``tasks`` table predates Phase 2 lacks ``kind``
    (and ``file_changes`` lacks ``applied_diff``) — every task read or
    write then fails, and Project DNA refresh, which reads task
    history, silently degrades with it. Idempotent: inspects first,
    alters only what is missing. Fresh databases already have the
    columns. (Found by the 2026-12-09 live verification sweep: the
    production tasks surface returned 500 while projects, sessions
    and architecture — whose schemas needed no ALTER — worked.)
    """
    from sqlalchemy import inspect as sa_inspect
    from sqlalchemy import text

    inspector = sa_inspect(sync_conn)
    tables = set(inspector.get_table_names())
    additions = {
        "tasks": {
            "kind": "ALTER TABLE tasks ADD COLUMN kind VARCHAR(16) NOT NULL DEFAULT 'feature'",
        },
        "file_changes": {
            "applied_diff": "ALTER TABLE file_changes ADD COLUMN applied_diff TEXT",
        },
    }
    for table, columns in additions.items():
        if table not in tables:
            continue
        existing = {col["name"] for col in inspector.get_columns(table)}
        for name, ddl in columns.items():
            if name not in existing:
                sync_conn.execute(text(ddl))


_CATALOGUE_CAPS_TEXT_ONLY = (
    '{"text": true, "vision": false, "toolCalling": false,'
    ' "structuredOutput": false, "streaming": false}'
)
_CATALOGUE_CAPS_TEXT_TOOLS = (
    '{"text": true, "vision": false, "toolCalling": true,'
    ' "structuredOutput": false, "streaming": false}'
)
_CATALOGUE_CAPS_FLAGSHIP = (
    '{"text": true, "vision": true, "toolCalling": true,'
    ' "structuredOutput": true, "streaming": false}'
)
_CATALOGUE_CAPS_FLAGSHIP_NO_STRUCTURED = (
    '{"text": true, "vision": true, "toolCalling": true,'
    ' "structuredOutput": false, "streaming": false}'
)
_CATALOGUE_CAPS_GROQ_GPT_OSS = (
    '{"text": true, "vision": false, "toolCalling": true,'
    ' "structuredOutput": true, "streaming": false}'
)
_CATALOGUE_PRICING_GEMINI_FREE = (
    '{"input_per_1m_usd": 0.0, "output_per_1m_usd": 0.0, "tier": "free",'
    ' "note": "Free of charge within free-tier rate limits'
    ' (verified at ai.google.dev, 2026-12-09)"}'
)
_CATALOGUE_PRICING_GROQ_FREE = (
    '{"input_per_1m_usd": 0.0, "output_per_1m_usd": 0.0, "tier": "free",'
    ' "limits": {"requests_per_minute": 30, "requests_per_day": 1000,'
    ' "tokens_per_day": 200000},'
    ' "note": "Groq free plan: $0 within 30 RPM / 1,000 requests/day /'
    ' 200K tokens/day per model (verified at console.groq.com/docs, 2026-12-09)"}'
)
_CATALOGUE_PRICING_OPENROUTER_FREE = (
    '{"input_per_1m_usd": 0.0, "output_per_1m_usd": 0.0, "tier": "free",'
    ' "note": "OpenRouter public models list: prompt and completion'
    ' priced $0 (fetched 2026-12-09)"}'
)
_CATALOGUE_NOW = "2026-12-09T00:00:00+00:00"

# The model catalogue as migrations 0004 + 0007 + 0008 + 0009 leave it
# (net effect, including 0007's capability updates to the 0004 rows and
# 0008's update of the gemini-2.5-pro row). Field order per row:
# (id, provider, model_id, display_name, capabilities_json, is_default,
# enabled, status, context_window, pricing_json).
_MODEL_CATALOGUE = [
    (
        "00000000-0000-4000-8000-000000000001",
        "local",
        "aethermind-custom-transformer",
        "AetherMind custom Transformer (research)",
        _CATALOGUE_CAPS_TEXT_ONLY,
        0,
        1,
        "active",
        None,
        None,
    ),
    (
        "00000000-0000-4000-8000-000000000002",
        "openrouter",
        "nvidia/nemotron-3-ultra-550b-a55b:free",
        "Nemotron 3 Ultra (free, via OpenRouter)",
        _CATALOGUE_CAPS_TEXT_TOOLS,
        1,
        1,
        "active",
        None,
        None,
    ),
    (
        "00000000-0000-4000-8000-000000000003",
        "openai",
        "gpt-4o",
        "GPT-4o (OpenAI — adapter pending, verify at adapter time)",
        _CATALOGUE_CAPS_FLAGSHIP,
        0,
        0,
        "unavailable",
        None,
        None,
    ),
    (
        "00000000-0000-4000-8000-000000000004",
        "anthropic",
        "claude-sonnet-4-5",
        "Claude Sonnet 4.5 (Anthropic — adapter pending, verify at adapter time)",
        _CATALOGUE_CAPS_FLAGSHIP,
        0,
        0,
        "unavailable",
        None,
        None,
    ),
    (
        "00000000-0000-4000-8000-000000000005",
        "google",
        "gemini-2.5-pro",
        "Gemini 2.5 Pro (Google — deprecated; API requests auto-route to gemini-3.8-flash)",
        _CATALOGUE_CAPS_FLAGSHIP,
        0,
        0,
        "unavailable",
        1_048_576,
        _CATALOGUE_PRICING_GEMINI_FREE,
    ),
    (
        "00000000-0000-4000-8000-000000000006",
        "xai",
        "grok-4",
        "Grok 4 (xAI — adapter pending, verify at adapter time)",
        _CATALOGUE_CAPS_FLAGSHIP_NO_STRUCTURED,
        0,
        0,
        "unavailable",
        None,
        None,
    ),
    (
        "00000000-0000-4000-8000-000000000007",
        "google",
        "gemini-3.8-flash",
        "Gemini 3.8 Flash (Google — free tier, verified 2026-12-09)",
        _CATALOGUE_CAPS_FLAGSHIP,
        0,
        0,
        "unavailable",
        1_048_576,
        _CATALOGUE_PRICING_GEMINI_FREE,
    ),
    (
        "00000000-0000-4000-8000-000000000008",
        "google",
        "gemini-3.5-flash-lite",
        "Gemini 3.5 Flash-Lite (Google — free tier, verified 2026-12-09)",
        _CATALOGUE_CAPS_FLAGSHIP,
        0,
        0,
        "unavailable",
        1_048_576,
        _CATALOGUE_PRICING_GEMINI_FREE,
    ),
    (
        "00000000-0000-4000-8000-000000000009",
        "groq",
        "openai/gpt-oss-120b",
        "GPT-OSS 120B (OpenAI via Groq — free plan, verified 2026-12-09)",
        _CATALOGUE_CAPS_GROQ_GPT_OSS,
        0,
        0,
        "unavailable",
        131_072,
        _CATALOGUE_PRICING_GROQ_FREE,
    ),
    (
        "00000000-0000-4000-8000-000000000010",
        "groq",
        "openai/gpt-oss-20b",
        "GPT-OSS 20B (OpenAI via Groq — free plan, verified 2026-12-09)",
        _CATALOGUE_CAPS_GROQ_GPT_OSS,
        0,
        0,
        "unavailable",
        131_072,
        _CATALOGUE_PRICING_GROQ_FREE,
    ),
    (
        "00000000-0000-4000-8000-000000000011",
        "groq",
        "qwen/qwen3.8-27b",
        "Qwen 3.8 27B (Alibaba via Groq — free plan, preview model, verified 2026-12-09)",
        _CATALOGUE_CAPS_TEXT_TOOLS,
        0,
        0,
        "unavailable",
        131_072,
        _CATALOGUE_PRICING_GROQ_FREE,
    ),
    (
        "00000000-0000-4000-8000-000000000012",
        "openrouter",
        "meta/muse-ember-1.1:free",
        "Muse Ember 1.1 (Meta via OpenRouter — free, live list 2026-12-09)",
        _CATALOGUE_CAPS_FLAGSHIP,
        0,
        1,
        "active",
        1_048_576,
        _CATALOGUE_PRICING_OPENROUTER_FREE,
    ),
    (
        "00000000-0000-4000-8000-000000000013",
        "openrouter",
        "particle-ai/particle-1:free",
        "Particle-1 (Particle AI via OpenRouter — free, live list 2026-12-09)",
        _CATALOGUE_CAPS_FLAGSHIP,
        0,
        1,
        "active",
        1_048_576,
        _CATALOGUE_PRICING_OPENROUTER_FREE,
    ),
    (
        "00000000-0000-4000-8000-000000000014",
        "openrouter",
        "recursive/flint-v1.1:free",
        "Flint 1.1 (Recursive via OpenRouter — free, live list 2026-12-09)",
        _CATALOGUE_CAPS_TEXT_TOOLS,
        0,
        1,
        "active",
        262_144,
        _CATALOGUE_PRICING_OPENROUTER_FREE,
    ),
    (
        "00000000-0000-4000-8000-000000000015",
        "openrouter",
        "nvidia/nemotron-3.5-lightning:free",
        "Nemotron 3.5 Lightning (NVIDIA via OpenRouter — free, live list 2026-12-09)",
        _CATALOGUE_CAPS_TEXT_TOOLS,
        0,
        1,
        "active",
        1_000_000,
        _CATALOGUE_PRICING_OPENROUTER_FREE,
    ),
    (
        "00000000-0000-4000-8000-000000000016",
        "openrouter",
        "google/gemma-4-31b-it:free",
        "Gemma 4 31B IT (Google via OpenRouter — free, live list 2026-12-09)",
        _CATALOGUE_CAPS_FLAGSHIP_NO_STRUCTURED,
        0,
        1,
        "active",
        262_144,
        _CATALOGUE_PRICING_OPENROUTER_FREE,
    ),
]


def _ensure_model_catalogue(sync_conn) -> None:  # type: ignore[no-untyped-def]
    """Seed the model catalogue in ensure mode (migrations 0004–0009).

    The catalogue rows live only in Alembic data migrations, but
    production runs ``PERSISTENCE_DDL_MODE=ensure``, where migrations
    never run — so an ensure-mode database had NO registry rows at
    all: the five OpenRouter free models of migration 0009 were
    unroutable and unlisted, and the direct-adapter rows the registry
    layer resolves against were missing (found by the 2026-12-09 live
    verification sweep: ``GET /v1/models`` listed only the live
    external backend). This hook mirrors the migrations' net effect
    exactly, with their insert-if-absent semantics: a row that already
    exists (seeded by a migration, mirrored by ``/v1/models``, or
    edited by an operator) is never modified — operator state,
    including a ``disabled`` veto, always wins. Ensure mode only: in
    migrations mode Alembic owns the catalogue.
    """
    from sqlalchemy import inspect as sa_inspect
    from sqlalchemy import text

    if _ddl_mode() != "ensure":
        return
    inspector = sa_inspect(sync_conn)
    if "models" not in inspector.get_table_names():
        return
    columns = {col["name"] for col in inspector.get_columns("models")}
    if "status" not in columns:
        # The registry-columns hook runs first in _create_engine; if
        # the column is somehow still absent the catalogue's status
        # values cannot be written — skip rather than break boot.
        return
    for (
        row_id,
        provider,
        model_id,
        display_name,
        capabilities_json,
        is_default,
        enabled,
        status,
        context_window,
        pricing_json,
    ) in _MODEL_CATALOGUE:
        existing = sync_conn.execute(
            text("SELECT id FROM models WHERE provider = :provider AND model_id = :model_id"),
            {"provider": provider, "model_id": model_id},
        ).first()
        if existing is not None:
            continue
        sync_conn.execute(
            text(
                "INSERT INTO models (id, provider, model_id, display_name,"
                " capabilities_json, is_default, enabled, status,"
                " context_window, pricing_json, version, created_at, updated_at)"
                " VALUES (:id, :provider, :model_id, :display_name,"
                " :capabilities_json, :is_default, :enabled, :status,"
                " :context_window, :pricing_json, NULL, :now, :now)"
            ),
            {
                "id": row_id,
                "provider": provider,
                "model_id": model_id,
                "display_name": display_name,
                "capabilities_json": capabilities_json,
                "is_default": is_default,
                "enabled": enabled,
                "status": status,
                "context_window": context_window,
                "pricing_json": pricing_json,
                "now": _CATALOGUE_NOW,
            },
        )


def _ensure_email_verified_column(sync_conn) -> None:  # type: ignore[no-untyped-def]
    """Add ``users.email_verified`` (migration 0013) in ensure mode.

    GRANDFATHERING: the ALTER's ``DEFAULT 1`` backfills every
    pre-existing row as verified in the same statement, so no
    existing account is ever gated by the new login check. Only
    registrations created afterwards with an explicit 0 start
    unverified. Idempotent: inspects first, alters only if missing.
    """
    from sqlalchemy import inspect as sa_inspect
    from sqlalchemy import text

    if "users" not in sa_inspect(sync_conn).get_table_names():
        return
    columns = {col["name"] for col in sa_inspect(sync_conn).get_columns("users")}
    if "email_verified" not in columns:
        sync_conn.execute(
            text("ALTER TABLE users ADD COLUMN email_verified INTEGER NOT NULL DEFAULT 1")
        )


def _ensure_repo_source_column(sync_conn) -> None:  # type: ignore[no-untyped-def]
    """Add ``customer_repos.source`` to databases created before it existed.

    ``create_all`` never alters an existing table, and ``source`` was
    added after the table first shipped (it records whether a repo was
    ingested publicly or via Connect GitHub, which gates the agent's
    push-back flow). Idempotent: inspects first, alters only if the
    column is missing. Databases created fresh already have it.
    """
    from sqlalchemy import inspect as sa_inspect
    from sqlalchemy import text

    columns = {col["name"] for col in sa_inspect(sync_conn).get_columns("customer_repos")}
    if "source" not in columns:
        sync_conn.execute(
            text(
                "ALTER TABLE customer_repos ADD COLUMN source VARCHAR(16) NOT NULL DEFAULT 'public'"
            )
        )


@dataclass(frozen=True)
class UserRecord:
    id: str
    email: str
    password_hash: str
    tier: str
    created_at: str
    is_active: bool
    # Default True = grandfathering: every construction site that
    # predates email verification (and every pre-existing account)
    # is verified; only the provider-on registration path passes
    # False explicitly.
    email_verified: bool = True


@dataclass(frozen=True)
class UserKeyRecord:
    key_hash: str
    key_id: str
    user_id: str
    label: str
    created_at: str
    revoked_at: str | None

    @property
    def revoked(self) -> bool:
        return self.revoked_at is not None


# ---------------------------------------------------------------------------
# In-memory backend (local development fallback)
# ---------------------------------------------------------------------------


class InMemoryBackend:
    """Per-process store. Same interface as the database backend."""

    name = "memory"

    def __init__(self) -> None:
        self._repos: dict[tuple[str, str], RepoRecord] = {}
        self._usage: dict[tuple[str, str], dict[str, int]] = {}
        self._users: dict[str, UserRecord] = {}
        self._user_keys: dict[str, UserKeyRecord] = {}
        self._reset_tokens: dict[str, dict[str, str | None]] = {}
        self._verification_tokens: dict[str, dict[str, str | None]] = {}
        self._identities: dict[tuple[str, str], tuple[str, str, str]] = {}
        self._session_state: dict[str, str] = {}
        self._totp: dict[str, TotpRecord] = {}
        self._github_connections: dict[str, GitHubConnectionRecord] = {}
        self._payments: dict[str, PaymentTransactionRecord] = {}
        self._subscriptions: dict[str, SubscriptionRecord] = {}
        self._agent_pushes: dict[str, AgentPushRecord] = {}
        self._lock = threading.Lock()

    def save_repo(self, record: RepoRecord) -> None:
        with self._lock:
            self._repos[(record.customer_id, record.repo_id)] = record

    def load_repos(self) -> list[RepoRecord]:
        with self._lock:
            return list(self._repos.values())

    def get_usage(self, customer_id: str, period: str) -> dict[str, int]:
        with self._lock:
            row = self._usage.get((customer_id, period))
            return dict(row) if row else {"searches": 0, "generations": 0}

    def increment_usage(self, customer_id: str, period: str, kind: str) -> dict[str, int]:
        column = _USAGE_COLUMNS[kind]
        with self._lock:
            row = self._usage.setdefault((customer_id, period), {"searches": 0, "generations": 0})
            row[column] += 1
            return dict(row)

    # -- users / keys / reset tokens ------------------------------------

    def create_user(self, user: UserRecord) -> bool:
        """Insert a user; False when the email is already registered."""
        with self._lock:
            if any(u.email == user.email for u in self._users.values()):
                return False
            self._users[user.id] = user
            return True

    def get_user_by_email(self, email: str) -> UserRecord | None:
        with self._lock:
            for user in self._users.values():
                if user.email == email:
                    return user
            return None

    def get_user_by_id(self, user_id: str) -> UserRecord | None:
        with self._lock:
            return self._users.get(user_id)

    def update_user_password(self, user_id: str, password_hash: str) -> bool:
        with self._lock:
            user = self._users.get(user_id)
            if user is None:
                return False
            self._users[user_id] = replace(user, password_hash=password_hash)
            return True

    def update_user_tier(self, user_id: str, tier: str) -> bool:
        with self._lock:
            user = self._users.get(user_id)
            if user is None:
                return False
            self._users[user_id] = replace(user, tier=tier)
            return True

    # -- GitHub connections + payments -----------------------------------

    def save_github_connection(self, record: GitHubConnectionRecord) -> None:
        with self._lock:
            self._github_connections[record.user_id] = _encrypt_connection(record)

    def get_github_connection(self, user_id: str) -> GitHubConnectionRecord | None:
        with self._lock:
            record = self._github_connections.get(user_id)
        return _decrypt_connection(record) if record is not None else None

    def delete_github_connection(self, user_id: str) -> None:
        with self._lock:
            self._github_connections.pop(user_id, None)

    def migrate_github_connection_tokens(self) -> int:
        with self._lock:
            legacy = [
                user_id
                for user_id, record in self._github_connections.items()
                if not token_crypto.is_encrypted(record.access_token)
            ]
            for user_id in legacy:
                self._github_connections[user_id] = _encrypt_connection(
                    self._github_connections[user_id]
                )
        return len(legacy)

    def save_payment_transaction(self, record: PaymentTransactionRecord) -> None:
        with self._lock:
            self._payments[record.reference] = record

    def get_payment_transaction(self, reference: str) -> PaymentTransactionRecord | None:
        with self._lock:
            return self._payments.get(reference)

    def list_payment_transactions(self, user_id: str) -> list[PaymentTransactionRecord]:
        with self._lock:
            rows = [r for r in self._payments.values() if r.user_id == user_id]
        return sorted(rows, key=lambda r: r.created_at, reverse=True)

    def save_subscription(self, record: SubscriptionRecord) -> None:
        with self._lock:
            self._subscriptions[record.subscription_id] = record

    def get_subscription(self, subscription_id: str) -> SubscriptionRecord | None:
        with self._lock:
            return self._subscriptions.get(subscription_id)

    def list_subscriptions(self, user_id: str) -> list[SubscriptionRecord]:
        """The user's subscription rows, current first.

        "Current" is the row with the newest applied event
        (``last_event_at``, tie-broken by ``updated_at``): the tier
        is derived from that row, so a late event for an old,
        replaced subscription can never outrank its successor.
        """
        with self._lock:
            rows = [r for r in self._subscriptions.values() if r.user_id == user_id]
        return sorted(rows, key=lambda r: (r.last_event_at, r.updated_at), reverse=True)

    def save_agent_push(self, record: AgentPushRecord) -> None:
        with self._lock:
            self._agent_pushes[record.id] = record

    def list_agent_pushes(self, user_id: str) -> list[AgentPushRecord]:
        with self._lock:
            rows = [r for r in self._agent_pushes.values() if r.user_id == user_id]
        return sorted(rows, key=lambda r: r.created_at, reverse=True)

    def save_user_key(self, record: UserKeyRecord) -> None:
        with self._lock:
            self._user_keys[record.key_hash] = record

    def get_user_key_by_hash(self, key_hash: str) -> UserKeyRecord | None:
        with self._lock:
            return self._user_keys.get(key_hash)

    def list_user_keys(self, user_id: str) -> list[UserKeyRecord]:
        with self._lock:
            keys = [k for k in self._user_keys.values() if k.user_id == user_id]
        return sorted(keys, key=lambda k: k.created_at)

    def revoke_user_key(self, user_id: str, key_id: str) -> bool:
        with self._lock:
            for key_hash, record in self._user_keys.items():
                if record.user_id == user_id and record.key_id == key_id:
                    if record.revoked:
                        return False
                    self._user_keys[key_hash] = UserKeyRecord(
                        key_hash=record.key_hash,
                        key_id=record.key_id,
                        user_id=record.user_id,
                        label=record.label,
                        created_at=record.created_at,
                        revoked_at=_now_iso(),
                    )
                    return True
            return False

    def save_reset_token(self, token_hash: str, user_id: str, expires_at: str) -> None:
        with self._lock:
            self._reset_tokens[token_hash] = {
                "user_id": user_id,
                "expires_at": expires_at,
                "used_at": None,
                "created_at": _now_iso(),
            }

    def consume_reset_token(self, token_hash: str) -> str | None:
        """Mark a token used and return its user id; None if invalid/expired/used."""
        with self._lock:
            row = self._reset_tokens.get(token_hash)
            if row is None or row["used_at"] is not None:
                return None
            if str(row["expires_at"]) <= _now_iso():
                return None
            row["used_at"] = _now_iso()
            return str(row["user_id"])

    def delete_reset_tokens_for_user(self, user_id: str) -> None:
        """Invalidate every outstanding reset token for the user."""
        with self._lock:
            self._reset_tokens = {
                h: r for h, r in self._reset_tokens.items() if r["user_id"] != user_id
            }
            self._verification_tokens = {
                h: r for h, r in self._verification_tokens.items() if r["user_id"] != user_id
            }

    def set_email_verified(self, user_id: str) -> bool:
        with self._lock:
            user = self._users.get(user_id)
            if user is None:
                return False
            self._users[user_id] = replace(user, email_verified=True)
            return True

    def save_verification_token(self, token_hash: str, user_id: str, expires_at: str) -> None:
        with self._lock:
            self._verification_tokens[token_hash] = {
                "user_id": user_id,
                "expires_at": expires_at,
                "used_at": None,
                "created_at": _now_iso(),
            }

    def consume_verification_token(self, token_hash: str) -> str | None:
        """Mark a token used and return its user id; None if invalid/expired/used."""
        with self._lock:
            row = self._verification_tokens.get(token_hash)
            if row is None or row["used_at"] is not None:
                return None
            if str(row["expires_at"]) <= _now_iso():
                return None
            row["used_at"] = _now_iso()
            return str(row["user_id"])

    def peek_verification_token(self, token_hash: str) -> str | None:
        """The user id a live verification token names, WITHOUT consuming it."""
        with self._lock:
            row = self._verification_tokens.get(token_hash)
            if row is None or row["used_at"] is not None:
                return None
            if str(row["expires_at"]) <= _now_iso():
                return None
            return str(row["user_id"])

    def delete_verification_tokens_for_user(self, user_id: str) -> None:
        """Invalidate every outstanding verification token for the user."""
        with self._lock:
            self._verification_tokens = {
                h: r for h, r in self._verification_tokens.items() if r["user_id"] != user_id
            }

    # -- social-login identities ------------------------------------------

    def get_identity_user_id(self, provider: str, subject: str) -> str | None:
        with self._lock:
            row = self._identities.get((provider, subject))
            return row[0] if row else None

    def save_identity(self, provider: str, subject: str, user_id: str, email: str) -> None:
        with self._lock:
            self._identities[(provider, subject)] = (user_id, email, _now_iso())

    def list_identities(self, user_id: str) -> list[tuple[str, str, str]]:
        with self._lock:
            return [
                (provider, subject, email)
                for (provider, subject), (uid, email, _created) in self._identities.items()
                if uid == user_id
            ]

    def delete_identities_for_user(self, user_id: str) -> None:
        with self._lock:
            self._identities = {
                key: value for key, value in self._identities.items() if value[0] != user_id
            }

    # -- session invalidation + TOTP + account deletion -------------------

    def get_tokens_valid_after(self, user_id: str) -> str | None:
        with self._lock:
            return self._session_state.get(user_id)

    def set_tokens_valid_after(self, user_id: str, when_iso: str) -> None:
        with self._lock:
            self._session_state[user_id] = when_iso

    def get_totp(self, user_id: str) -> TotpRecord | None:
        with self._lock:
            return self._totp.get(user_id)

    def save_totp(self, record: TotpRecord) -> None:
        with self._lock:
            self._totp[record.user_id] = record

    def delete_totp(self, user_id: str) -> None:
        with self._lock:
            self._totp.pop(user_id, None)

    def delete_user(self, user_id: str) -> bool:
        """Remove the user and every account-scoped record. True if existed."""
        with self._lock:
            if user_id not in self._users:
                return False
            del self._users[user_id]
            self._user_keys = {h: r for h, r in self._user_keys.items() if r.user_id != user_id}
            self._reset_tokens = {
                h: r for h, r in self._reset_tokens.items() if r["user_id"] != user_id
            }
            self._identities = {k: v for k, v in self._identities.items() if v[0] != user_id}
            self._session_state.pop(user_id, None)
            self._totp.pop(user_id, None)
            self._github_connections.pop(user_id, None)
            self._payments = {k: v for k, v in self._payments.items() if v.user_id != user_id}
            self._subscriptions = {
                k: v for k, v in self._subscriptions.items() if v.user_id != user_id
            }
            return True

    def delete_customer_data(self, customer_id: str) -> None:
        """Remove persisted repo registry rows + usage counters for a key id."""
        with self._lock:
            self._repos = {key: r for key, r in self._repos.items() if r.customer_id != customer_id}
            self._usage = {
                key: value for key, value in self._usage.items() if key[0] != customer_id
            }

    def close(self) -> None:
        pass


# ---------------------------------------------------------------------------
# Database backend (async SQLAlchemy on a dedicated loop thread)
# ---------------------------------------------------------------------------


class DatabaseBackend:
    """Postgres-backed store; owns its event loop so sync callers can use it."""

    name = "database"

    def __init__(self, database_url: str, *, call_timeout_seconds: float = 30.0) -> None:
        self._url = normalize_database_url(database_url)
        self._timeout = call_timeout_seconds
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._run_loop, name="aethermind-store-loop", daemon=True
        )
        self._thread.start()
        try:
            self._engine = self._call(self._create_engine())
        except Exception:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=5)
            raise

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def _call(self, coro: Coroutine[Any, Any, _T]) -> _T:
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return future.result(timeout=self._timeout)

    async def _create_engine(self):  # type: ignore[no-untyped-def]
        from sqlalchemy import text
        from sqlalchemy.ext.asyncio import create_async_engine

        engine = create_async_engine(self._url, pool_pre_ping=True)
        async with engine.begin() as conn:
            await conn.execute(text("SELECT 1"))
            if _ddl_mode() == "ensure":
                # Importing the task store registers the Phase 1 tables
                # on the shared metadata so create_all covers them too
                # (additive only — create_all never alters or drops).
                from apps.api.core import task_store as _task_store  # noqa: F401

                await conn.run_sync(_metadata.create_all)
            await conn.run_sync(_ensure_repo_source_column)
            await conn.run_sync(_ensure_email_verified_column)
            await conn.run_sync(_ensure_model_registry_columns)
            await conn.run_sync(_ensure_phase2_columns)
            await conn.run_sync(_ensure_model_catalogue)
        return engine

    # -- repos ---------------------------------------------------------

    async def _save_repo(self, record: RepoRecord) -> None:
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        values = {
            "customer_id": record.customer_id,
            "repo_id": record.repo_id,
            "git_url": record.git_url,
            "size_bytes": record.size_bytes,
            "files_indexed": record.files_indexed,
            "chunks": record.chunks,
            "index_json": record.index_json,
            "source": record.source,
            "updated_at": _now_iso(),
        }
        updates = {k: v for k, v in values.items() if k not in ("customer_id", "repo_id")}
        dialect = self._engine.dialect.name
        stmt: Any
        if dialect == "postgresql":
            stmt = (
                pg_insert(customer_repos_table)
                .values(**values)
                .on_conflict_do_update(index_elements=["customer_id", "repo_id"], set_=updates)
            )
        elif dialect == "sqlite":
            stmt = (
                sqlite_insert(customer_repos_table)
                .values(**values)
                .on_conflict_do_update(index_elements=["customer_id", "repo_id"], set_=updates)
            )
        else:  # pragma: no cover - production is Postgres; tests use sqlite
            stmt = None
            async with self._engine.begin() as conn:
                existing = await conn.execute(
                    select(customer_repos_table.c.repo_id).where(
                        customer_repos_table.c.customer_id == record.customer_id,
                        customer_repos_table.c.repo_id == record.repo_id,
                    )
                )
                if existing.first() is None:
                    await conn.execute(customer_repos_table.insert().values(**values))
                else:
                    await conn.execute(
                        update(customer_repos_table)
                        .where(
                            customer_repos_table.c.customer_id == record.customer_id,
                            customer_repos_table.c.repo_id == record.repo_id,
                        )
                        .values(**updates)
                    )
            return
        async with self._engine.begin() as conn:
            await conn.execute(stmt)

    async def _load_repos(self) -> list[RepoRecord]:
        async with self._engine.connect() as conn:
            result = await conn.execute(select(customer_repos_table))
            rows = result.mappings().all()
        return [
            RepoRecord(
                customer_id=row["customer_id"],
                repo_id=row["repo_id"],
                git_url=row["git_url"],
                size_bytes=row["size_bytes"],
                files_indexed=row["files_indexed"],
                chunks=row["chunks"],
                index_json=row["index_json"],
                source=str(row["source"] or "public"),
            )
            for row in rows
        ]

    # -- usage ---------------------------------------------------------

    async def _get_usage(self, customer_id: str, period: str) -> dict[str, int]:
        async with self._engine.connect() as conn:
            result = await conn.execute(
                select(api_usage_table.c.searches, api_usage_table.c.generations).where(
                    api_usage_table.c.customer_id == customer_id,
                    api_usage_table.c.period == period,
                )
            )
            row = result.mappings().first()
        if row is None:
            return {"searches": 0, "generations": 0}
        return {"searches": row["searches"], "generations": row["generations"]}

    async def _increment_usage(self, customer_id: str, period: str, kind: str) -> dict[str, int]:
        column = _USAGE_COLUMNS[kind]
        async with self._engine.begin() as conn:
            result = await conn.execute(
                select(api_usage_table).where(
                    api_usage_table.c.customer_id == customer_id,
                    api_usage_table.c.period == period,
                )
            )
            if result.first() is None:
                await conn.execute(
                    api_usage_table.insert().values(
                        customer_id=customer_id,
                        period=period,
                        searches=1 if column == "searches" else 0,
                        generations=1 if column == "generations" else 0,
                    )
                )
            else:
                await conn.execute(
                    update(api_usage_table)
                    .where(
                        api_usage_table.c.customer_id == customer_id,
                        api_usage_table.c.period == period,
                    )
                    .values(**{column: api_usage_table.c[column] + 1})
                )
        return await self._get_usage(customer_id, period)

    # -- users / keys / reset tokens ------------------------------------

    async def _create_user(self, user: UserRecord) -> bool:
        from sqlalchemy.exc import IntegrityError

        try:
            async with self._engine.begin() as conn:
                await conn.execute(
                    users_table.insert().values(
                        id=user.id,
                        email=user.email,
                        password_hash=user.password_hash,
                        tier=user.tier,
                        created_at=user.created_at,
                        is_active=1 if user.is_active else 0,
                        email_verified=1 if user.email_verified else 0,
                    )
                )
            return True
        except IntegrityError:
            return False

    async def _get_user(self, *, email: str | None = None, user_id: str | None = None) -> object:
        column = users_table.c.email if email is not None else users_table.c.id
        value = email if email is not None else user_id
        async with self._engine.connect() as conn:
            result = await conn.execute(select(users_table).where(column == value))
            row = result.mappings().first()
        if row is None:
            return None
        return UserRecord(
            id=row["id"],
            email=row["email"],
            password_hash=row["password_hash"],
            tier=row["tier"],
            created_at=row["created_at"],
            is_active=bool(row["is_active"]),
            # Grandfathering: a row from before the column existed
            # (ensure hook not yet run) reads as verified.
            email_verified=bool(row["email_verified"]) if "email_verified" in row else True,
        )

    async def _update_user_password(self, user_id: str, password_hash: str) -> bool:
        async with self._engine.begin() as conn:
            result = await conn.execute(
                update(users_table)
                .where(users_table.c.id == user_id)
                .values(password_hash=password_hash)
            )
            return (result.rowcount or 0) > 0

    async def _update_user_tier(self, user_id: str, tier: str) -> bool:
        async with self._engine.begin() as conn:
            result = await conn.execute(
                update(users_table).where(users_table.c.id == user_id).values(tier=tier)
            )
            return (result.rowcount or 0) > 0

    async def _save_github_connection(self, record: GitHubConnectionRecord) -> None:
        stored = _encrypt_connection(record)
        await self._upsert_row(
            github_connections_table,
            {
                "user_id": stored.user_id,
                "github_login": stored.github_login,
                "access_token": stored.access_token,
                "scope": stored.scope,
                "connected_at": stored.connected_at,
            },
            ["user_id"],
        )

    async def _get_github_connection(self, user_id: str) -> GitHubConnectionRecord | None:
        async with self._engine.connect() as conn:
            result = await conn.execute(
                select(github_connections_table).where(
                    github_connections_table.c.user_id == user_id
                )
            )
            row = result.mappings().first()
        if row is None:
            return None
        return _decrypt_connection(
            GitHubConnectionRecord(
                user_id=str(row["user_id"]),
                github_login=str(row["github_login"]),
                access_token=str(row["access_token"]),
                scope=str(row["scope"]),
                connected_at=str(row["connected_at"]),
            )
        )

    async def _migrate_github_connection_tokens(self) -> int:
        """Rewrite legacy plaintext token rows encrypted (audit H-2).

        Idempotent: rows already carrying the ``enc:v1:`` prefix are
        skipped, so running this on every boot costs one SELECT.
        """
        async with self._engine.connect() as conn:
            result = await conn.execute(
                select(
                    github_connections_table.c.user_id,
                    github_connections_table.c.access_token,
                )
            )
            rows = [(str(r[0]), str(r[1])) for r in result.all()]
        migrated = 0
        async with self._engine.begin() as conn:
            for user_id, stored_token in rows:
                if token_crypto.is_encrypted(stored_token):
                    continue
                await conn.execute(
                    update(github_connections_table)
                    .where(github_connections_table.c.user_id == user_id)
                    .values(access_token=token_crypto.encrypt_token(stored_token))
                )
                migrated += 1
        return migrated

    async def _delete_github_connection(self, user_id: str) -> None:
        from sqlalchemy import delete as sa_delete

        async with self._engine.begin() as conn:
            await conn.execute(
                sa_delete(github_connections_table).where(
                    github_connections_table.c.user_id == user_id
                )
            )

    async def _save_payment_transaction(self, record: PaymentTransactionRecord) -> None:
        await self._upsert_row(
            payment_transactions_table,
            {
                "reference": record.reference,
                "user_id": record.user_id,
                "provider": record.provider,
                "plan": record.plan,
                "amount_minor": record.amount_minor,
                "currency": record.currency,
                "status": record.status,
                "created_at": record.created_at,
                "paid_at": record.paid_at,
            },
            ["reference"],
        )

    async def _save_agent_push(self, record: AgentPushRecord) -> None:
        await self._upsert_row(
            agent_push_log_table,
            {
                "id": record.id,
                "user_id": record.user_id,
                "customer_id": record.customer_id,
                "repo_id": record.repo_id,
                "repo_full_name": record.repo_full_name,
                "branch": record.branch,
                "pr_url": record.pr_url,
                "status": record.status,
                "reason": record.reason,
                "created_at": record.created_at,
            },
            ["id"],
        )

    async def _list_agent_pushes(self, user_id: str) -> list[AgentPushRecord]:
        async with self._engine.connect() as conn:
            result = await conn.execute(
                select(agent_push_log_table)
                .where(agent_push_log_table.c.user_id == user_id)
                .order_by(agent_push_log_table.c.created_at.desc())
            )
            rows = result.mappings().all()
        return [
            AgentPushRecord(
                id=str(row["id"]),
                user_id=str(row["user_id"]),
                customer_id=str(row["customer_id"]),
                repo_id=str(row["repo_id"]),
                repo_full_name=str(row["repo_full_name"]),
                branch=str(row["branch"]),
                pr_url=str(row["pr_url"]) if row["pr_url"] else None,
                status=str(row["status"]),
                reason=str(row["reason"]),
                created_at=str(row["created_at"]),
            )
            for row in rows
        ]

    async def _get_payment_transaction(self, reference: str) -> PaymentTransactionRecord | None:
        async with self._engine.connect() as conn:
            result = await conn.execute(
                select(payment_transactions_table).where(
                    payment_transactions_table.c.reference == reference
                )
            )
            row = result.mappings().first()
        if row is None:
            return None
        return PaymentTransactionRecord(
            reference=str(row["reference"]),
            user_id=str(row["user_id"]),
            provider=str(row["provider"]),
            plan=str(row["plan"]),
            amount_minor=int(row["amount_minor"]),
            currency=str(row["currency"]),
            status=str(row["status"]),
            created_at=str(row["created_at"]),
            paid_at=str(row["paid_at"]) if row["paid_at"] else None,
        )

    async def _list_payment_transactions(self, user_id: str) -> list[PaymentTransactionRecord]:
        async with self._engine.connect() as conn:
            result = await conn.execute(
                select(payment_transactions_table)
                .where(payment_transactions_table.c.user_id == user_id)
                .order_by(payment_transactions_table.c.created_at.desc())
            )
            rows = result.mappings().all()
        return [
            PaymentTransactionRecord(
                reference=str(row["reference"]),
                user_id=str(row["user_id"]),
                provider=str(row["provider"]),
                plan=str(row["plan"]),
                amount_minor=int(row["amount_minor"]),
                currency=str(row["currency"]),
                status=str(row["status"]),
                created_at=str(row["created_at"]),
                paid_at=str(row["paid_at"]) if row["paid_at"] else None,
            )
            for row in rows
        ]

    async def _save_subscription(self, record: SubscriptionRecord) -> None:
        await self._upsert_row(
            user_subscriptions_table,
            {
                "subscription_id": record.subscription_id,
                "user_id": record.user_id,
                "customer_id": record.customer_id,
                "price_id": record.price_id,
                "product_id": record.product_id,
                "plan": record.plan,
                "status": record.status,
                "current_period_start": record.current_period_start,
                "current_period_end": record.current_period_end,
                "cancel_at_period_end": 1 if record.cancel_at_period_end else 0,
                "last_event_at": record.last_event_at,
                "created_at": record.created_at,
                "updated_at": record.updated_at,
            },
            ["subscription_id"],
        )

    async def _get_subscription(self, subscription_id: str) -> SubscriptionRecord | None:
        async with self._engine.connect() as conn:
            result = await conn.execute(
                select(user_subscriptions_table).where(
                    user_subscriptions_table.c.subscription_id == subscription_id
                )
            )
            row = result.mappings().first()
        return _subscription_from_row(row) if row is not None else None

    async def _list_subscriptions(self, user_id: str) -> list[SubscriptionRecord]:
        async with self._engine.connect() as conn:
            result = await conn.execute(
                select(user_subscriptions_table)
                .where(user_subscriptions_table.c.user_id == user_id)
                .order_by(
                    user_subscriptions_table.c.last_event_at.desc(),
                    user_subscriptions_table.c.updated_at.desc(),
                )
            )
            rows = result.mappings().all()
        return [_subscription_from_row(row) for row in rows]

    async def _save_user_key(self, record: UserKeyRecord) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(
                user_api_keys_table.insert().values(
                    key_hash=record.key_hash,
                    key_id=record.key_id,
                    user_id=record.user_id,
                    label=record.label,
                    created_at=record.created_at,
                    revoked_at=record.revoked_at,
                )
            )

    async def _get_user_key_by_hash(self, key_hash: str) -> object:
        async with self._engine.connect() as conn:
            result = await conn.execute(
                select(user_api_keys_table).where(user_api_keys_table.c.key_hash == key_hash)
            )
            row = result.mappings().first()
        if row is None:
            return None
        return UserKeyRecord(
            key_hash=row["key_hash"],
            key_id=row["key_id"],
            user_id=row["user_id"],
            label=row["label"],
            created_at=row["created_at"],
            revoked_at=row["revoked_at"],
        )

    async def _list_user_keys(self, user_id: str) -> list[UserKeyRecord]:
        async with self._engine.connect() as conn:
            result = await conn.execute(
                select(user_api_keys_table)
                .where(user_api_keys_table.c.user_id == user_id)
                .order_by(user_api_keys_table.c.created_at)
            )
            rows = result.mappings().all()
        return [
            UserKeyRecord(
                key_hash=row["key_hash"],
                key_id=row["key_id"],
                user_id=row["user_id"],
                label=row["label"],
                created_at=row["created_at"],
                revoked_at=row["revoked_at"],
            )
            for row in rows
        ]

    async def _revoke_user_key(self, user_id: str, key_id: str) -> bool:
        async with self._engine.begin() as conn:
            result = await conn.execute(
                update(user_api_keys_table)
                .where(
                    user_api_keys_table.c.user_id == user_id,
                    user_api_keys_table.c.key_id == key_id,
                    user_api_keys_table.c.revoked_at.is_(None),
                )
                .values(revoked_at=_now_iso())
            )
            return (result.rowcount or 0) > 0

    async def _save_reset_token(self, token_hash: str, user_id: str, expires_at: str) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(
                password_reset_tokens_table.insert().values(
                    token_hash=token_hash,
                    user_id=user_id,
                    expires_at=expires_at,
                    used_at=None,
                    created_at=_now_iso(),
                )
            )

    async def _consume_reset_token(self, token_hash: str) -> str | None:
        async with self._engine.begin() as conn:
            result = await conn.execute(
                select(password_reset_tokens_table).where(
                    password_reset_tokens_table.c.token_hash == token_hash
                )
            )
            row = result.mappings().first()
            if row is None or row["used_at"] is not None:
                return None
            if str(row["expires_at"]) <= _now_iso():
                return None
            await conn.execute(
                update(password_reset_tokens_table)
                .where(password_reset_tokens_table.c.token_hash == token_hash)
                .values(used_at=_now_iso())
            )
            return str(row["user_id"])

    def create_user(self, user: UserRecord) -> bool:
        return bool(self._call(self._create_user(user)))

    def get_user_by_email(self, email: str) -> UserRecord | None:
        return self._call(self._get_user(email=email))  # type: ignore[return-value]

    def get_user_by_id(self, user_id: str) -> UserRecord | None:
        return self._call(self._get_user(user_id=user_id))  # type: ignore[return-value]

    def update_user_password(self, user_id: str, password_hash: str) -> bool:
        return bool(self._call(self._update_user_password(user_id, password_hash)))

    def save_user_key(self, record: UserKeyRecord) -> None:
        self._call(self._save_user_key(record))

    def get_user_key_by_hash(self, key_hash: str) -> UserKeyRecord | None:
        return self._call(self._get_user_key_by_hash(key_hash))  # type: ignore[return-value]

    def list_user_keys(self, user_id: str) -> list[UserKeyRecord]:
        return self._call(self._list_user_keys(user_id))

    def revoke_user_key(self, user_id: str, key_id: str) -> bool:
        return bool(self._call(self._revoke_user_key(user_id, key_id)))

    async def _delete_reset_tokens_for_user(self, user_id: str) -> None:
        from sqlalchemy import delete as sa_delete

        async with self._engine.begin() as conn:
            await conn.execute(
                sa_delete(password_reset_tokens_table).where(
                    password_reset_tokens_table.c.user_id == user_id
                )
            )

    async def _set_email_verified(self, user_id: str) -> bool:
        async with self._engine.begin() as conn:
            result = await conn.execute(
                update(users_table).where(users_table.c.id == user_id).values(email_verified=1)
            )
            return (result.rowcount or 0) > 0

    async def _save_verification_token(
        self, token_hash: str, user_id: str, expires_at: str
    ) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(
                email_verification_tokens_table.insert().values(
                    token_hash=token_hash,
                    user_id=user_id,
                    expires_at=expires_at,
                    used_at=None,
                    created_at=_now_iso(),
                )
            )

    async def _consume_verification_token(self, token_hash: str) -> str | None:
        async with self._engine.begin() as conn:
            result = await conn.execute(
                select(email_verification_tokens_table).where(
                    email_verification_tokens_table.c.token_hash == token_hash
                )
            )
            row = result.mappings().first()
            if row is None or row["used_at"] is not None:
                return None
            if str(row["expires_at"]) <= _now_iso():
                return None
            await conn.execute(
                update(email_verification_tokens_table)
                .where(email_verification_tokens_table.c.token_hash == token_hash)
                .values(used_at=_now_iso())
            )
            return str(row["user_id"])

    async def _peek_verification_token(self, token_hash: str) -> str | None:
        async with self._engine.connect() as conn:
            result = await conn.execute(
                select(email_verification_tokens_table).where(
                    email_verification_tokens_table.c.token_hash == token_hash
                )
            )
            row = result.mappings().first()
        if row is None or row["used_at"] is not None:
            return None
        if str(row["expires_at"]) <= _now_iso():
            return None
        return str(row["user_id"])

    async def _delete_verification_tokens_for_user(self, user_id: str) -> None:
        from sqlalchemy import delete as sa_delete

        async with self._engine.begin() as conn:
            await conn.execute(
                sa_delete(email_verification_tokens_table).where(
                    email_verification_tokens_table.c.user_id == user_id
                )
            )

    def save_reset_token(self, token_hash: str, user_id: str, expires_at: str) -> None:
        self._call(self._save_reset_token(token_hash, user_id, expires_at))

    def consume_reset_token(self, token_hash: str) -> str | None:
        return self._call(self._consume_reset_token(token_hash))

    def delete_reset_tokens_for_user(self, user_id: str) -> None:
        self._call(self._delete_reset_tokens_for_user(user_id))

    def set_email_verified(self, user_id: str) -> bool:
        return bool(self._call(self._set_email_verified(user_id)))

    def save_verification_token(self, token_hash: str, user_id: str, expires_at: str) -> None:
        self._call(self._save_verification_token(token_hash, user_id, expires_at))

    def consume_verification_token(self, token_hash: str) -> str | None:
        return self._call(self._consume_verification_token(token_hash))

    def peek_verification_token(self, token_hash: str) -> str | None:
        return self._call(self._peek_verification_token(token_hash))

    def delete_verification_tokens_for_user(self, user_id: str) -> None:
        self._call(self._delete_verification_tokens_for_user(user_id))

    async def _get_identity_user_id(self, provider: str, subject: str) -> str | None:
        async with self._engine.connect() as conn:
            result = await conn.execute(
                select(oauth_identities_table.c.user_id).where(
                    oauth_identities_table.c.provider == provider,
                    oauth_identities_table.c.subject == subject,
                )
            )
            row = result.first()
        return str(row[0]) if row else None

    async def _save_identity(self, provider: str, subject: str, user_id: str, email: str) -> None:
        from sqlalchemy.exc import IntegrityError

        try:
            async with self._engine.begin() as conn:
                await conn.execute(
                    oauth_identities_table.insert().values(
                        provider=provider,
                        subject=subject,
                        user_id=user_id,
                        email=email,
                        created_at=_now_iso(),
                    )
                )
        except IntegrityError:
            pass  # already linked (concurrent first sign-in) — not an error

    async def _list_identities(self, user_id: str) -> list[tuple[str, str, str]]:
        async with self._engine.connect() as conn:
            result = await conn.execute(
                select(
                    oauth_identities_table.c.provider,
                    oauth_identities_table.c.subject,
                    oauth_identities_table.c.email,
                ).where(oauth_identities_table.c.user_id == user_id)
            )
            rows = result.all()
        return [(str(r[0]), str(r[1]), str(r[2])) for r in rows]

    async def _delete_identities_for_user(self, user_id: str) -> None:
        from sqlalchemy import delete as sa_delete

        async with self._engine.begin() as conn:
            await conn.execute(
                sa_delete(oauth_identities_table).where(oauth_identities_table.c.user_id == user_id)
            )

    async def _get_tokens_valid_after(self, user_id: str) -> str | None:
        async with self._engine.connect() as conn:
            result = await conn.execute(
                select(user_session_state_table.c.tokens_valid_after).where(
                    user_session_state_table.c.user_id == user_id
                )
            )
            row = result.first()
        return str(row[0]) if row else None

    async def _upsert_row(self, table: Table, values: dict, pk_names: list[str]) -> None:
        """Dialect-aware insert-or-update (same pattern as _save_repo)."""
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        updates = {k: v for k, v in values.items() if k not in pk_names}
        dialect = self._engine.dialect.name
        stmt: Any
        if dialect == "postgresql":
            stmt = (
                pg_insert(table)
                .values(**values)
                .on_conflict_do_update(index_elements=pk_names, set_=updates)
            )
        elif dialect == "sqlite":
            stmt = (
                sqlite_insert(table)
                .values(**values)
                .on_conflict_do_update(index_elements=pk_names, set_=updates)
            )
        else:  # pragma: no cover - production is Postgres; tests use sqlite
            async with self._engine.begin() as conn:
                where = [table.c[name] == values[name] for name in pk_names]
                existing = await conn.execute(select(table.c[pk_names[0]]).where(*where))
                if existing.first() is None:
                    await conn.execute(table.insert().values(**values))
                else:
                    await conn.execute(update(table).where(*where).values(**updates))
            return
        async with self._engine.begin() as conn:
            await conn.execute(stmt)

    async def _set_tokens_valid_after(self, user_id: str, when_iso: str) -> None:
        await self._upsert_row(
            user_session_state_table,
            {"user_id": user_id, "tokens_valid_after": when_iso},
            ["user_id"],
        )

    async def _get_totp(self, user_id: str) -> TotpRecord | None:
        import json as _json

        async with self._engine.connect() as conn:
            result = await conn.execute(
                select(user_totp_table).where(user_totp_table.c.user_id == user_id)
            )
            row = result.mappings().first()
        if row is None:
            return None
        return TotpRecord(
            user_id=str(row["user_id"]),
            secret=str(row["secret"]),
            enabled=bool(row["enabled"]),
            last_step=int(row["last_step"]),
            recovery_hashes=tuple(_json.loads(row["recovery_hashes"] or "[]")),
            created_at=str(row["created_at"]),
        )

    async def _save_totp(self, record: TotpRecord) -> None:
        import json as _json

        values = {
            "user_id": record.user_id,
            "secret": record.secret,
            "enabled": 1 if record.enabled else 0,
            "last_step": record.last_step,
            "recovery_hashes": _json.dumps(list(record.recovery_hashes)),
            "created_at": record.created_at,
        }
        await self._upsert_row(user_totp_table, values, ["user_id"])

    async def _delete_totp(self, user_id: str) -> None:
        from sqlalchemy import delete as sa_delete

        async with self._engine.begin() as conn:
            await conn.execute(
                sa_delete(user_totp_table).where(user_totp_table.c.user_id == user_id)
            )

    async def _delete_user(self, user_id: str) -> bool:
        from sqlalchemy import delete as sa_delete

        async with self._engine.begin() as conn:
            for table, column in (
                (user_api_keys_table, user_api_keys_table.c.user_id),
                (password_reset_tokens_table, password_reset_tokens_table.c.user_id),
                (email_verification_tokens_table, email_verification_tokens_table.c.user_id),
                (oauth_identities_table, oauth_identities_table.c.user_id),
                (user_session_state_table, user_session_state_table.c.user_id),
                (user_totp_table, user_totp_table.c.user_id),
                (github_connections_table, github_connections_table.c.user_id),
                (payment_transactions_table, payment_transactions_table.c.user_id),
                (user_subscriptions_table, user_subscriptions_table.c.user_id),
            ):
                await conn.execute(sa_delete(table).where(column == user_id))
            result = await conn.execute(sa_delete(users_table).where(users_table.c.id == user_id))
        return bool(result.rowcount)

    async def _delete_customer_data(self, customer_id: str) -> None:
        from sqlalchemy import delete as sa_delete

        async with self._engine.begin() as conn:
            await conn.execute(
                sa_delete(customer_repos_table).where(
                    customer_repos_table.c.customer_id == customer_id
                )
            )
            await conn.execute(
                sa_delete(api_usage_table).where(api_usage_table.c.customer_id == customer_id)
            )

    def update_user_tier(self, user_id: str, tier: str) -> bool:
        return self._call(self._update_user_tier(user_id, tier))

    def save_github_connection(self, record: GitHubConnectionRecord) -> None:
        self._call(self._save_github_connection(record))

    def get_github_connection(self, user_id: str) -> GitHubConnectionRecord | None:
        return self._call(self._get_github_connection(user_id))

    def migrate_github_connection_tokens(self) -> int:
        return int(self._call(self._migrate_github_connection_tokens()))

    def delete_github_connection(self, user_id: str) -> None:
        self._call(self._delete_github_connection(user_id))

    def save_payment_transaction(self, record: PaymentTransactionRecord) -> None:
        self._call(self._save_payment_transaction(record))

    def get_payment_transaction(self, reference: str) -> PaymentTransactionRecord | None:
        return self._call(self._get_payment_transaction(reference))

    def list_payment_transactions(self, user_id: str) -> list[PaymentTransactionRecord]:
        return self._call(self._list_payment_transactions(user_id))

    def save_subscription(self, record: SubscriptionRecord) -> None:
        self._call(self._save_subscription(record))

    def get_subscription(self, subscription_id: str) -> SubscriptionRecord | None:
        return self._call(self._get_subscription(subscription_id))

    def list_subscriptions(self, user_id: str) -> list[SubscriptionRecord]:
        return self._call(self._list_subscriptions(user_id))

    def save_agent_push(self, record: AgentPushRecord) -> None:
        self._call(self._save_agent_push(record))

    def list_agent_pushes(self, user_id: str) -> list[AgentPushRecord]:
        return self._call(self._list_agent_pushes(user_id))

    def get_tokens_valid_after(self, user_id: str) -> str | None:
        return self._call(self._get_tokens_valid_after(user_id))

    def set_tokens_valid_after(self, user_id: str, when_iso: str) -> None:
        self._call(self._set_tokens_valid_after(user_id, when_iso))

    def get_totp(self, user_id: str) -> TotpRecord | None:
        return self._call(self._get_totp(user_id))

    def save_totp(self, record: TotpRecord) -> None:
        self._call(self._save_totp(record))

    def delete_totp(self, user_id: str) -> None:
        self._call(self._delete_totp(user_id))

    def delete_user(self, user_id: str) -> bool:
        return self._call(self._delete_user(user_id))

    def delete_customer_data(self, customer_id: str) -> None:
        self._call(self._delete_customer_data(customer_id))

    def get_identity_user_id(self, provider: str, subject: str) -> str | None:
        return self._call(self._get_identity_user_id(provider, subject))

    def save_identity(self, provider: str, subject: str, user_id: str, email: str) -> None:
        self._call(self._save_identity(provider, subject, user_id, email))

    def list_identities(self, user_id: str) -> list[tuple[str, str, str]]:
        return self._call(self._list_identities(user_id))

    def delete_identities_for_user(self, user_id: str) -> None:
        self._call(self._delete_identities_for_user(user_id))

    # -- sync facade over the async implementation ----------------------

    def save_repo(self, record: RepoRecord) -> None:
        self._call(self._save_repo(record))

    def load_repos(self) -> list[RepoRecord]:
        return self._call(self._load_repos())

    def get_usage(self, customer_id: str, period: str) -> dict[str, int]:
        return self._call(self._get_usage(customer_id, period))

    def increment_usage(self, customer_id: str, period: str, kind: str) -> dict[str, int]:
        return self._call(self._increment_usage(customer_id, period, kind))

    def close(self) -> None:
        async def _dispose() -> None:
            await self._engine.dispose()

        with _suppress():
            self._call(_dispose())
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5)


class _suppress:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: object) -> bool:
        return True


# ---------------------------------------------------------------------------
# Facade used by routes and lifespan
# ---------------------------------------------------------------------------


class StoreFacade:
    """Sync store API; writes are best-effort (logged, never raised)."""

    def __init__(self, backend: InMemoryBackend | DatabaseBackend) -> None:
        self.backend = backend

    @property
    def persistent(self) -> bool:
        return self.backend.name == "database"

    def save_repo(self, record: RepoRecord) -> None:
        try:
            self.backend.save_repo(record)
        except Exception as exc:
            log.warning("store_save_repo_failed", repo_id=record.repo_id, error=repr(exc))

    def load_repos(self) -> list[RepoRecord]:
        try:
            return self.backend.load_repos()
        except Exception as exc:
            log.warning("store_load_repos_failed", error=repr(exc))
            return []

    def save_agent_push(self, record: AgentPushRecord) -> None:
        try:
            self.backend.save_agent_push(record)
        except Exception as exc:
            log.warning("store_save_agent_push_failed", error=repr(exc))

    def list_agent_pushes(self, user_id: str) -> list[AgentPushRecord]:
        try:
            return self.backend.list_agent_pushes(user_id)
        except Exception as exc:
            log.warning("store_list_agent_pushes_failed", error=repr(exc))
            return []

    def get_usage(self, customer_id: str, period: str) -> dict[str, int]:
        try:
            return self.backend.get_usage(customer_id, period)
        except Exception as exc:
            log.warning("store_get_usage_failed", error=repr(exc))
            return {"searches": 0, "generations": 0}

    def increment_usage(self, customer_id: str, period: str, kind: str) -> dict[str, int]:
        try:
            return self.backend.increment_usage(customer_id, period, kind)
        except Exception as exc:
            log.warning("store_increment_usage_failed", error=repr(exc))
            return self.get_usage(customer_id, period)

    def delete_customer_data(self, customer_id: str) -> None:
        try:
            self.backend.delete_customer_data(customer_id)
        except Exception as exc:
            log.warning(
                "store_delete_customer_data_failed", customer_id=customer_id, error=repr(exc)
            )

    def close(self) -> None:
        with _suppress():
            self.backend.close()


class UserStoreFacade:
    """Sync user/key store API over the same backend as :class:`StoreFacade`.

    Unlike the repo/usage facade, errors PROPAGATE here: account writes
    (registration, key creation, password reset) must fail loudly rather
    than silently half-succeed. Read callers that must never break a
    request (the auth middleware's dynamic-key lookup) guard themselves.
    """

    def __init__(self, backend: InMemoryBackend | DatabaseBackend) -> None:
        self.backend = backend

    @property
    def persistent(self) -> bool:
        return self.backend.name == "database"

    def create_user(self, user: UserRecord) -> bool:
        return self.backend.create_user(user)

    def get_user_by_email(self, email: str) -> UserRecord | None:
        return self.backend.get_user_by_email(email)

    def get_user_by_id(self, user_id: str) -> UserRecord | None:
        return self.backend.get_user_by_id(user_id)

    def update_user_password(self, user_id: str, password_hash: str) -> bool:
        return self.backend.update_user_password(user_id, password_hash)

    def update_user_tier(self, user_id: str, tier: str) -> bool:
        return self.backend.update_user_tier(user_id, tier)

    def save_github_connection(self, record: GitHubConnectionRecord) -> None:
        self.backend.save_github_connection(record)

    def get_github_connection(self, user_id: str) -> GitHubConnectionRecord | None:
        return self.backend.get_github_connection(user_id)

    def migrate_github_connection_tokens(self) -> int:
        return self.backend.migrate_github_connection_tokens()

    def delete_github_connection(self, user_id: str) -> None:
        self.backend.delete_github_connection(user_id)

    def save_payment_transaction(self, record: PaymentTransactionRecord) -> None:
        self.backend.save_payment_transaction(record)

    def get_payment_transaction(self, reference: str) -> PaymentTransactionRecord | None:
        return self.backend.get_payment_transaction(reference)

    def list_payment_transactions(self, user_id: str) -> list[PaymentTransactionRecord]:
        return self.backend.list_payment_transactions(user_id)

    def save_subscription(self, record: SubscriptionRecord) -> None:
        self.backend.save_subscription(record)

    def get_subscription(self, subscription_id: str) -> SubscriptionRecord | None:
        return self.backend.get_subscription(subscription_id)

    def list_subscriptions(self, user_id: str) -> list[SubscriptionRecord]:
        return self.backend.list_subscriptions(user_id)

    def get_current_subscription(self, user_id: str) -> SubscriptionRecord | None:
        """The subscription row the user's tier is derived from.

        ``list_subscriptions`` is ordered current-first (newest
        applied event wins), so this is simply its head — or None
        when the user has never had a tracked subscription.
        """
        rows = self.backend.list_subscriptions(user_id)
        return rows[0] if rows else None

    def save_user_key(self, record: UserKeyRecord) -> None:
        self.backend.save_user_key(record)

    def get_user_key_by_hash(self, key_hash: str) -> UserKeyRecord | None:
        return self.backend.get_user_key_by_hash(key_hash)

    def list_user_keys(self, user_id: str) -> list[UserKeyRecord]:
        return self.backend.list_user_keys(user_id)

    def revoke_user_key(self, user_id: str, key_id: str) -> bool:
        return self.backend.revoke_user_key(user_id, key_id)

    def save_reset_token(self, token_hash: str, user_id: str, expires_at: str) -> None:
        self.backend.save_reset_token(token_hash, user_id, expires_at)

    def consume_reset_token(self, token_hash: str) -> str | None:
        return self.backend.consume_reset_token(token_hash)

    def delete_reset_tokens_for_user(self, user_id: str) -> None:
        self.backend.delete_reset_tokens_for_user(user_id)

    def set_email_verified(self, user_id: str) -> bool:
        return self.backend.set_email_verified(user_id)

    def save_verification_token(self, token_hash: str, user_id: str, expires_at: str) -> None:
        self.backend.save_verification_token(token_hash, user_id, expires_at)

    def consume_verification_token(self, token_hash: str) -> str | None:
        return self.backend.consume_verification_token(token_hash)

    def peek_verification_token(self, token_hash: str) -> str | None:
        return self.backend.peek_verification_token(token_hash)

    def delete_verification_tokens_for_user(self, user_id: str) -> None:
        self.backend.delete_verification_tokens_for_user(user_id)

    def get_identity_user_id(self, provider: str, subject: str) -> str | None:
        return self.backend.get_identity_user_id(provider, subject)

    def save_identity(self, provider: str, subject: str, user_id: str, email: str) -> None:
        self.backend.save_identity(provider, subject, user_id, email)

    def list_identities(self, user_id: str) -> list[tuple[str, str, str]]:
        return self.backend.list_identities(user_id)

    def delete_identities_for_user(self, user_id: str) -> None:
        self.backend.delete_identities_for_user(user_id)

    def get_tokens_valid_after(self, user_id: str) -> str | None:
        return self.backend.get_tokens_valid_after(user_id)

    def set_tokens_valid_after(self, user_id: str, when_iso: str) -> None:
        self.backend.set_tokens_valid_after(user_id, when_iso)

    def get_totp(self, user_id: str) -> TotpRecord | None:
        return self.backend.get_totp(user_id)

    def save_totp(self, record: TotpRecord) -> None:
        self.backend.save_totp(record)

    def delete_totp(self, user_id: str) -> None:
        self.backend.delete_totp(user_id)

    def delete_user(self, user_id: str) -> bool:
        return self.backend.delete_user(user_id)

    def close(self) -> None:
        with _suppress():
            self.backend.close()


def _ddl_mode() -> str:
    """The configured persistence DDL mode (Technical Spec V3 §4)."""
    try:
        from apps.api.core.config import settings as _settings

        return _settings.persistence_ddl_mode
    except Exception:  # noqa: BLE001 - config must never break boot
        return "ensure"


def build_store(settings: Settings) -> StoreFacade:
    """Database-backed store when reachable; in-memory fallback otherwise."""
    try:
        backend = DatabaseBackend(settings.database_url)
        log.info("persistent_store_ready", backend="database")
        return StoreFacade(backend)
    except Exception as exc:
        log.warning(
            "persistent_store_unavailable_falling_back_to_memory",
            error=repr(exc),
        )
        return StoreFacade(InMemoryBackend())


def record_for_repo(
    customer_id: str,
    repo_id: str,
    git_url: str,
    index: RepoIndex,
    size_bytes: int,
    source: str = "public",
) -> RepoRecord:
    return RepoRecord(
        customer_id=customer_id,
        repo_id=repo_id,
        git_url=git_url,
        size_bytes=size_bytes,
        files_indexed=index.stats.files_indexed,
        chunks=index.stats.chunks,
        index_json=index.dumps(),
        source=source,
    )


__all__ = [
    "AgentPushRecord",
    "DatabaseBackend",
    "GitHubConnectionRecord",
    "InMemoryBackend",
    "PaymentTransactionRecord",
    "RepoRecord",
    "StoreFacade",
    "SubscriptionRecord",
    "TotpRecord",
    "UserKeyRecord",
    "UserRecord",
    "UserStoreFacade",
    "build_store",
    "record_for_repo",
]
