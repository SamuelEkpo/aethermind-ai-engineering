"""
Health and readiness endpoints.

/health      — liveness probe: is the process up? No external dependencies checked.
/health/ready — readiness probe: are downstream dependencies (DB, cache) reachable?

Readiness performs a real connectivity check against the clients the lifespan
wired up in apps.api.main (``app.state.db_engine`` / ``app.state.redis_client``).
Postgres and Redis are optional in the current dev stage — no route needs them
yet — so an unreachable dependency reports ``degraded`` (still HTTP 200: the
API can serve), rather than failing readiness outright. When the lifespan has
not run (e.g. a bare TestClient in unit tests), there are no clients to check
and the endpoint keeps its original ``{"status": "ready"}`` response.
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Request

router = APIRouter(tags=["health"])

_CHECK_TIMEOUT_S = 2.0
# Readiness patience (audit finding H-3): Neon free-tier compute
# suspends when idle and a cold wake takes longer than one 2s probe,
# so a single-shot check flapped between "ready" and "degraded" on
# exactly the idle service it usually monitors — and the public
# status page renders that flap. A failed first probe is retried
# once after a short pause with a longer budget before anything is
# reported unavailable: "warming" is not "down".
_RETRY_DELAY_S = 1.0
_RETRY_TIMEOUT_S = 5.0


@router.get("/health")
@router.head("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


async def _probe_db(engine: Any, timeout_s: float) -> bool:
    from sqlalchemy import text

    async with asyncio.timeout(timeout_s):
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    return True


async def _check_db(engine: Any) -> str:
    if engine is None:
        return "unavailable"
    try:
        await _probe_db(engine, _CHECK_TIMEOUT_S)
        return "ok"
    except Exception:
        pass
    await asyncio.sleep(_RETRY_DELAY_S)
    try:
        await _probe_db(engine, _RETRY_TIMEOUT_S)
        return "ok"
    except Exception:
        return "unavailable"


async def _probe_redis(client: Any, timeout_s: float) -> bool:
    async with asyncio.timeout(timeout_s):
        await client.ping()
    return True


async def _check_redis(client: Any) -> str:
    if client is None:
        return "unavailable"
    try:
        await _probe_redis(client, _CHECK_TIMEOUT_S)
        return "ok"
    except Exception:
        pass
    await asyncio.sleep(_RETRY_DELAY_S)
    try:
        await _probe_redis(client, _RETRY_TIMEOUT_S)
        return "ok"
    except Exception:
        return "unavailable"


@router.get("/health/ready")
async def readiness(request: Request) -> dict[str, Any]:
    state = request.app.state
    if not hasattr(state, "db_engine") and not hasattr(state, "redis_client"):
        # Lifespan never ran (unit tests, import-time checks): no clients
        # were configured, so there is nothing to check.
        return {"status": "ready"}

    checks = {
        "database": await _check_db(getattr(state, "db_engine", None)),
        "redis": await _check_redis(getattr(state, "redis_client", None)),
    }
    status = "ready" if all(value == "ok" for value in checks.values()) else "degraded"
    return {"status": status, "checks": checks}
