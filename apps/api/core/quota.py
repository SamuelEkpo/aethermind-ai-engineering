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
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

import structlog
from fastapi import HTTPException, Request

from apps.api.core import customer_repos
from apps.api.core.config import settings
from apps.api.core.persistence import StoreFacade

log = structlog.get_logger(__name__)

TIER_NAMES = ("trial", "starter", "pro", "custom", "admin")

# (searches/month, generations/month); None = unlimited.
_TIER_LIMITS: dict[str, tuple[int | None, int | None]] = {
    "trial": (200, 25),
    "starter": (2_000, 200),
    "pro": (10_000, 1_000),
    "admin": (None, None),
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
    # User-minted keys carry their account's tier, recorded on the
    # request by the auth middleware; env-configured keys resolve
    # through the env tier mapping as before.
    state_tier = getattr(request.state, "key_tier", None)
    if isinstance(state_tier, str) and state_tier in TIER_NAMES:
        tier = state_tier
    else:
        tier = tier_for_customer(customer_id)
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


def check_quota(request: Request, kind: str) -> QuotaStatus:
    """Raise 429 if the caller has exhausted this month's ``kind`` quota."""
    status = quota_status(request)
    if not settings.quota_enabled:
        return status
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
    "limits_for_tier",
    "quota_headers",
    "quota_status",
    "record_usage",
    "tier_for_customer",
]
