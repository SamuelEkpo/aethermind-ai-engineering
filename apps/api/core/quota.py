"""Monthly per-key quota enforcement (final stage).

Settled pricing (docs/market-sale.md §2) promises monthly allowances —
searches and generation calls — per tier. This module enforces them in
code:

- usage is counted per API-key identity (the same key id used for
  per-customer repo isolation) per calendar month (UTC);
- counters live in the persistent store (Postgres in production, see
  ``apps/api/core/persistence.py``), so they survive restarts;
- a key's tier comes from the ``AETHERMIND_API_KEY_TIERS`` env mapping
  (``key_id:tier`` pairs); unmapped keys get
  ``settings.quota_default_tier`` (Free Trial by default);
- when a counter reaches the tier limit, the next request of that kind
  is rejected with **429** and a JSON body naming the tier, the limit,
  the usage so far, the period and the reset date — no silent failures;
- only *successful* searches/generations are counted: a request that
  fails validation, 404s or errors upstream never consumes quota.

The ``admin`` tier is unlimited (for Samuel's own key once mapped);
``custom`` uses the generous configurable defaults in settings until a
per-customer arrangement replaces them.

The same tiers also carry the entitlement counts the pricing page
promises (audit H-2) — repositories per customer bucket (trial 1,
starter 1, pro 5) and API keys per account (trial 1, starter 1,
pro 3) — enforced by :func:`enforce_repo_limit` and
:func:`enforce_api_key_limit`, and the trial lifetime (audit M-1):
a trial *account's* keys stop passing :func:`check_quota`
``settings.trial_duration_days`` after the account registered, until
it upgrades. Env-configured keys have no account and are never
trial-expired; paid and admin tiers are unaffected.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import structlog
from fastapi import HTTPException, Request

from apps.api.core import customer_repos
from apps.api.core.config import settings
from apps.api.core.persistence import StoreFacade, UserRecord

log = structlog.get_logger(__name__)

TIER_NAMES = ("trial", "starter", "pro", "custom", "admin")

# (searches/month, generations/month); None = unlimited.
_TIER_LIMITS: dict[str, tuple[int | None, int | None]] = {
    "trial": (200, 25),
    "starter": (2_000, 200),
    "pro": (10_000, 1_000),
    "admin": (None, None),
}

# Entitlement counts promised by the pricing page (site/index.html,
# site/dashboard.html plan table, docs/market-sale.md §2); None =
# unlimited. "custom" resolves through settings (negotiated per
# customer, generous defaults until then).
_TIER_REPO_LIMITS: dict[str, int | None] = {
    "trial": 1,
    "starter": 1,
    "pro": 5,
    "admin": None,
}
_TIER_KEY_LIMITS: dict[str, int | None] = {
    "trial": 1,
    "starter": 1,
    "pro": 3,
    "admin": None,
}

_KIND_TO_COLUMN = {"search": "searches", "generation": "generations"}


@dataclass(frozen=True)
class QuotaStatus:
    tier: str
    period: str
    searches_used: int
    searches_limit: int | None
    generations_used: int
    generations_limit: int | None


def current_period(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).strftime("%Y-%m")


def _next_period_start(period: str) -> str:
    year, month = (int(part) for part in period.split("-"))
    if month == 12:
        return f"{year + 1}-01-01"
    return f"{year}-{month + 1:02d}-01"


def tier_for_customer(customer_id: str) -> str:
    tier = settings.api_key_tier_map.get(customer_id, settings.quota_default_tier)
    return tier if tier in TIER_NAMES else settings.quota_default_tier


def limits_for_tier(tier: str) -> tuple[int | None, int | None]:
    if tier == "custom":
        return (settings.quota_custom_searches, settings.quota_custom_generations)
    return _TIER_LIMITS.get(tier, _TIER_LIMITS["trial"])


def repo_limit_for_tier(tier: str) -> int | None:
    """Max ingested repositories per customer bucket; None = unlimited."""
    if tier == "custom":
        return settings.quota_custom_repos
    return _TIER_REPO_LIMITS.get(tier, _TIER_REPO_LIMITS["trial"])


def key_limit_for_tier(tier: str) -> int | None:
    """Max active API keys per customer account; None = unlimited."""
    if tier == "custom":
        return settings.quota_custom_keys
    return _TIER_KEY_LIMITS.get(tier, _TIER_KEY_LIMITS["trial"])


def _tier_for_request(request: Request, customer_id: str) -> str:
    """The caller's tier: account tier for user-minted keys (recorded on
    the request by the auth middleware), env tier mapping otherwise."""
    state_tier = getattr(request.state, "key_tier", None)
    if isinstance(state_tier, str) and state_tier in TIER_NAMES:
        return state_tier
    return tier_for_customer(customer_id)


def get_store(request: Request) -> StoreFacade:
    """The app's store, lazily created (in-memory) if lifespan didn't run."""
    store = getattr(request.app.state, "usage_store", None)
    if store is None:
        from apps.api.core.persistence import InMemoryBackend

        store = StoreFacade(InMemoryBackend())
        request.app.state.usage_store = store
    return store


def quota_status(request: Request, customer_id: str | None = None) -> QuotaStatus:
    customer_id = customer_id or customer_repos.customer_id_for_request(request)
    tier = _tier_for_request(request, customer_id)
    searches_limit, generations_limit = limits_for_tier(tier)
    period = current_period()
    usage = get_store(request).get_usage(customer_id, period)
    return QuotaStatus(
        tier=tier,
        period=period,
        searches_used=usage["searches"],
        searches_limit=searches_limit,
        generations_used=usage["generations"],
        generations_limit=generations_limit,
    )


# ---------------------------------------------------------------------------
# Trial lifetime (audit M-1)
# ---------------------------------------------------------------------------


def trial_ends_at(user: UserRecord) -> datetime:
    """When a trial account's access ends (registration + trial window)."""
    started = datetime.fromisoformat(user.created_at)
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    return started + timedelta(days=settings.trial_duration_days)


def trial_days_remaining(user: UserRecord, now: datetime | None = None) -> int:
    """Whole days of trial left (ceil, so the last partial day counts)."""
    remaining = (trial_ends_at(user) - (now or datetime.now(UTC))).total_seconds()
    return max(0, math.ceil(remaining / 86_400))


def trial_expired(user: UserRecord, now: datetime | None = None) -> bool:
    return user.tier == "trial" and (now or datetime.now(UTC)) >= trial_ends_at(user)


def trial_status_for_user(user: UserRecord) -> tuple[str | None, int | None]:
    """(trial_ends_at ISO, days remaining) for trial users, else (None, None)."""
    if user.tier != "trial":
        return None, None
    return trial_ends_at(user).isoformat(), trial_days_remaining(user)


def _enforce_trial_not_expired(request: Request) -> None:
    """429 ``trial_expired`` when a trial *account's* key is past its window.

    Only user-minted keys can expire: the auth middleware records the
    owning account on the request (``request.state.user_id``) for those
    keys alone, so env-configured keys — including Samuel's — never
    reach the lookup. An account upgraded to a paid tier passes again
    immediately, because the middleware re-reads the account (and its
    current tier) on every request.
    """
    user_id = getattr(request.state, "user_id", None)
    if not user_id or getattr(request.state, "key_tier", None) != "trial":
        return
    try:
        from apps.api.core.auth import get_user_store

        user = get_user_store(request).get_user_by_id(str(user_id))
    except Exception as exc:  # store trouble must not 500 the request
        log.warning("trial_expiry_lookup_failed", error=repr(exc))
        return
    if user is None or not trial_expired(user):
        return
    ends = trial_ends_at(user)
    log.warning("trial_expired", user_id=user.id, trial_ended_on=ends.date().isoformat())
    raise HTTPException(
        status_code=429,
        detail={
            "error": "trial_expired",
            "message": (
                f"Your {settings.trial_duration_days}-day free trial ended on "
                f"{ends.date().isoformat()}. Upgrade to a paid plan to keep "
                "using the API; your keys, repositories and usage history "
                "are unchanged."
            ),
            "tier": "trial",
            "trial_duration_days": settings.trial_duration_days,
            "trial_ended_on": ends.date().isoformat(),
        },
    )


# ---------------------------------------------------------------------------
# Entitlement counts (audit H-2)
# ---------------------------------------------------------------------------


def enforce_repo_limit(
    request: Request,
    customer_id: str,
    incoming_repo_id: str,
    *,
    tier: str | None = None,
) -> None:
    """429 when ingesting one more repo would exceed the tier's repo cap.

    Counts the caller's existing bucket (per-API-key isolation, the
    same bucket searches read). Re-ingesting a repo the caller already
    has is a refresh, not a new repo, and always passes. Existing
    over-limit data is never deleted — only new ingests are refused.
    ``tier`` may be given explicitly by JWT-authenticated routes (the
    GitHub-connect flow), where the request carries no key tier.
    """
    tier = tier or _tier_for_request(request, customer_id)
    limit = repo_limit_for_tier(tier)
    if limit is None:
        return
    bucket = customer_repos.get_customer_store(request).get(customer_id, {})
    if incoming_repo_id in bucket:
        return
    used = len(bucket)
    if used >= limit:
        log.warning("repo_limit_exceeded", tier=tier, used=used, limit=limit)
        raise HTTPException(
            status_code=429,
            detail={
                "error": "repo_limit_exceeded",
                "message": (
                    f"Repository limit reached for the {tier} tier: "
                    f"{used}/{limit} repositories ingested. "
                    "Upgrade the plan to ingest more repositories."
                ),
                "kind": "repos",
                "tier": tier,
                "used": used,
                "limit": limit,
            },
        )


def enforce_api_key_limit(tier: str, active_keys: int) -> None:
    """429 when an account already holds its tier's active-key cap."""
    limit = key_limit_for_tier(tier)
    if limit is None or active_keys < limit:
        return
    log.warning("api_key_limit_exceeded", tier=tier, used=active_keys, limit=limit)
    raise HTTPException(
        status_code=429,
        detail={
            "error": "api_key_limit_exceeded",
            "message": (
                f"API key limit reached for the {tier} tier: "
                f"{active_keys}/{limit} active keys. "
                "Revoke a key or upgrade the plan to create more."
            ),
            "kind": "api_keys",
            "tier": tier,
            "used": active_keys,
            "limit": limit,
        },
    )


def check_quota(request: Request, kind: str) -> QuotaStatus:
    """Raise 429 if the caller has exhausted this month's ``kind`` quota."""
    status = quota_status(request)
    if not settings.quota_enabled:
        return status
    _enforce_trial_not_expired(request)
    column = _KIND_TO_COLUMN[kind]
    used = status.searches_used if kind == "search" else status.generations_used
    limit = status.searches_limit if kind == "search" else status.generations_limit
    if limit is not None and used >= limit:
        log.warning(
            "quota_exceeded",
            tier=status.tier,
            kind=kind,
            used=used,
            limit=limit,
            period=status.period,
        )
        raise HTTPException(
            status_code=429,
            detail={
                "error": "monthly_quota_exceeded",
                "message": (
                    f"Monthly {column} quota exceeded for the {status.tier} tier: "
                    f"{used}/{limit} used in {status.period}. "
                    "Quota resets on the 1st of next month, or upgrade the plan."
                ),
                "kind": column,
                "tier": status.tier,
                "used": used,
                "limit": limit,
                "period": status.period,
                "resets_on": _next_period_start(status.period),
            },
        )
    return status


def quota_headers(request: Request) -> dict[str, str]:
    """Quota state as response headers, computed from the real counters.

    Lets clients pace themselves without an extra /v1/usage call
    (developer-API best practice; the IETF RateLimit fields in
    RFC 9331 cover short windows, while this is a monthly quota, so
    explicit X-Quota-* names are used). Limit headers are omitted for
    unlimited tiers rather than sent as a made-up number.
    """
    status = quota_status(request)
    headers = {
        "X-Quota-Tier": status.tier,
        "X-Quota-Period": status.period,
        "X-Quota-Searches-Used": str(status.searches_used),
        "X-Quota-Generations-Used": str(status.generations_used),
    }
    if status.searches_limit is not None:
        headers["X-Quota-Searches-Limit"] = str(status.searches_limit)
        headers["X-Quota-Searches-Remaining"] = str(
            max(0, status.searches_limit - status.searches_used)
        )
    if status.generations_limit is not None:
        headers["X-Quota-Generations-Limit"] = str(status.generations_limit)
        headers["X-Quota-Generations-Remaining"] = str(
            max(0, status.generations_limit - status.generations_used)
        )
    return headers


def record_usage(request: Request, kind: str) -> None:
    """Count one successful ``kind`` request against the caller's quota."""
    if not settings.quota_enabled:
        return
    customer_id = customer_repos.customer_id_for_request(request)
    get_store(request).increment_usage(customer_id, current_period(), kind)


__all__ = [
    "TIER_NAMES",
    "QuotaStatus",
    "check_quota",
    "current_period",
    "enforce_api_key_limit",
    "enforce_repo_limit",
    "key_limit_for_tier",
    "limits_for_tier",
    "quota_headers",
    "quota_status",
    "record_usage",
    "repo_limit_for_tier",
    "tier_for_customer",
    "trial_days_remaining",
    "trial_ends_at",
    "trial_expired",
    "trial_status_for_user",
]
