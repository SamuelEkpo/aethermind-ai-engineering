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


@router.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


async def _check_db(engine: Any) -> str:
    if engine is None:
        return "unavailable"
    try:
        from sqlalchemy import text

        async with asyncio.timeout(_CHECK_TIMEOUT_S):
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        return "ok"
    except Exception:
        return "unavailable"


async def _check_redis(client: Any) -> str:
    if client is None:
        return "unavailable"
    try:
        async with asyncio.timeout(_CHECK_TIMEOUT_S):
            await client.ping()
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
