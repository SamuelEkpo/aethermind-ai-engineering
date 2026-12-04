"""Monthly usage / quota status endpoint.

``GET /v1/usage`` returns the caller's tier, the current period and
how much of each monthly allowance (searches, generations) they have
used — the same counters quota enforcement checks, so customers can
see a 429 coming instead of being surprised by it.
"""

from __future__ import annotations

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel

from apps.api.core import quota

router = APIRouter(prefix="/v1", tags=["usage"])


class UsageBucket(BaseModel):
    used: int
    limit: int | None  # None = unlimited (admin tier)


class UsageResponse(BaseModel):
    tier: str
    period: str
    searches: UsageBucket
    generations: UsageBucket
    quota_enforced: bool


@router.get("/usage", response_model=UsageResponse)
def usage(request: Request, response: Response) -> UsageResponse:
    status = quota.quota_status(request)
    response.headers.update(quota.quota_headers(request))
    return UsageResponse(
        tier=status.tier,
        period=status.period,
        searches=UsageBucket(used=status.searches_used, limit=status.searches_limit),
        generations=UsageBucket(used=status.generations_used, limit=status.generations_limit),
        quota_enforced=quota.settings.quota_enabled,
    )


__all__ = ["router"]
