"""
AetherMind API — application entrypoint.

This module builds the FastAPI app via a factory function so tests can spin
up isolated instances, and so lifespan-managed resources (DB pools, model
loaders, etc.) have one clear place to live as the project grows.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from apps.api.core.config import settings
from apps.api.core.logging import configure_logging
from apps.api.core.routing import build_external_backend
from apps.api.core.security import (
    ApiKeyAuthMiddleware,
    RateLimitMiddleware,
    warn_if_auth_disabled,
)
from apps.api.routes.generate import router as generate_router
from apps.api.routes.health import router as health_router
from apps.api.routes.search import router as search_router

if TYPE_CHECKING:
    from packages.inference import InferenceEngine

log = structlog.get_logger(__name__)

_INIT_TIMEOUT_S = 3.0


def _try_load_engine() -> InferenceEngine | None:
    """Load InferenceEngine if a checkpoint exists; otherwise leave unloaded."""
    checkpoint = Path(settings.model_checkpoint_dir) / "lm_tiny"
    tokenizer = Path(settings.model_checkpoint_dir) / "tokenizer" / "tokenizer.json"

    # Also accept the explicit path used by train_lm defaults
    if not checkpoint.exists():
        checkpoint = Path("training/checkpoints/lm_tiny")
    if not tokenizer.exists():
        tokenizer = Path("training/checkpoints/tokenizer/tokenizer.json")

    if not checkpoint.exists() or not tokenizer.exists():
        return None

    from packages.inference import InferenceEngine

    return InferenceEngine(
        checkpoint_dir=checkpoint,
        tokenizer_path=tokenizer,
        device=settings.device,
    )


async def _try_init_db() -> Any | None:
    """Create the async DB engine and verify connectivity; None when unavailable.

    Mirrors _try_load_engine: Postgres is optional infrastructure in the
    current dev stage, so a missing/unreachable database must never stop
    the API from starting — readiness reports it as degraded instead.
    """
    engine: Any | None = None
    try:
        from sqlalchemy import text
        from sqlalchemy.ext.asyncio import create_async_engine

        engine = create_async_engine(settings.database_url, pool_pre_ping=True)
        async with asyncio.timeout(_INIT_TIMEOUT_S):
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        return engine
    except Exception as exc:  # connection refused, bad URL, timeout, ...
        log.warning("db_unavailable", error=str(exc))
        if engine is not None:
            with suppress(Exception):
                await engine.dispose()
        return None


async def _try_init_redis() -> Any | None:
    """Create the Redis client and verify connectivity; None when unavailable."""
    client: Any | None = None
    try:
        import redis.asyncio as redis_async

        client = redis_async.from_url(
            settings.redis_url,
            socket_connect_timeout=_INIT_TIMEOUT_S,
            socket_timeout=_INIT_TIMEOUT_S,
        )
        async with asyncio.timeout(_INIT_TIMEOUT_S):
            await client.ping()
        return client
    except Exception as exc:  # connection refused, timeout, ...
        log.warning("redis_unavailable", error=str(exc))
        if client is not None:
            with suppress(Exception):
                await client.aclose()
        return None


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    configure_logging()
    app.state.engine = _try_load_engine()
    app.state.external_backend = build_external_backend(settings)
    # Phase 8: DB engine and Redis client are wired up here, following the
    # _try_load_engine pattern — each is None when its service is not
    # reachable, and /health/ready reports that as "degraded", not a crash.
    app.state.db_engine = await _try_init_db()
    app.state.redis_client = await _try_init_redis()
    yield
    app.state.engine = None
    if app.state.external_backend is not None:
        app.state.external_backend.close()
    app.state.external_backend = None
    if getattr(app.state, "db_engine", None) is not None:
        await app.state.db_engine.dispose()
    app.state.db_engine = None
    if getattr(app.state, "redis_client", None) is not None:
        await app.state.redis_client.aclose()
    app.state.redis_client = None
    app.state.code_index = None


def create_app() -> FastAPI:
    app = FastAPI(
        title=settings.app_name,
        debug=settings.app_debug,
        lifespan=lifespan,
    )

    # API protection for /v1/* (see apps.api.core.security). Middleware runs
    # in the reverse of the order added, so the effective request order is:
    # CORS (outermost, so even 401/429 responses carry CORS headers) ->
    # rate limit (throttles by key/IP before auth work) -> API-key auth.
    app.add_middleware(ApiKeyAuthMiddleware, key_hashes=settings.api_key_hash_set)
    app.add_middleware(
        RateLimitMiddleware,
        max_requests=settings.rate_limit_requests,
        window_seconds=settings.rate_limit_window_seconds,
        enabled=settings.rate_limit_enabled,
    )
    origins = settings.cors_origin_list
    if "*" in origins:
        # Wildcard origins are refused: with API keys in play an allow-list
        # is the only safe configuration. Credentials are never enabled —
        # auth travels in the X-API-Key header, not cookies.
        log.warning("cors_wildcard_origin_refused")
        origins = [origin for origin in origins if origin != "*"]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type", "X-API-Key"],
    )
    warn_if_auth_disabled(settings.api_auth_enabled)

    app.include_router(health_router)
    app.include_router(generate_router)
    app.include_router(search_router)

    return app


app = create_app()
