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

from apps.api.core import customer_repos, persistence
from apps.api.core.config import (
    normalize_database_url,
    production_debug_error,
    production_secret_error,
    settings,
)
from apps.api.core.logging import configure_logging
from apps.api.core.routing import build_external_backend
from apps.api.core.security import (
    ApiKeyAuthMiddleware,
    RateLimitMiddleware,
    SecurityHeadersMiddleware,
    warn_if_auth_disabled,
)
from apps.api.routes.admin import router as admin_router
from apps.api.routes.agent import router as agent_router
from apps.api.routes.assistant import router as assistant_router
from apps.api.routes.auth import router as auth_router
from apps.api.routes.billing import router as billing_router
from apps.api.routes.generate import router as generate_router
from apps.api.routes.github_connect import router as github_connect_router
from apps.api.routes.health import router as health_router
from apps.api.routes.lab import router as lab_router
from apps.api.routes.oauth import router as oauth_router
from apps.api.routes.plugins import router as plugins_router
from apps.api.routes.voice import router as voice_router
from apps.api.routes.projects import router as projects_router
from apps.api.routes.repos import router as repos_router
from apps.api.routes.search import router as search_router
from apps.api.routes.tasks import router as tasks_router
from apps.api.routes.usage import router as usage_router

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


# Hosted Postgres (Neon free tier) suspends its compute when idle, and a
# cold wake plus TLS handshake can take well over a single short timeout —
# so the initial connect is retried with growing per-attempt timeouts and
# backoff (~45 s worst case) instead of giving up after one attempt and
# running without a database for the life of the process.
_DB_CONNECT_TIMEOUTS_S = (3.0, 5.0, 8.0, 8.0, 8.0)
_DB_CONNECT_BACKOFF_S = (1.0, 2.0, 3.0, 5.0)


async def _try_init_db() -> Any | None:
    """Create the async DB engine and verify connectivity; None when unavailable.

    Mirrors _try_load_engine: Postgres is optional infrastructure in the
    current dev stage, so a missing/unreachable database must never stop
    the API from starting — readiness reports it as degraded instead.
    """
    try:
        from sqlalchemy import text
        from sqlalchemy.ext.asyncio import create_async_engine

        # Provider URLs (e.g. Neon) carry libpq params asyncpg rejects;
        # normalize before handing the URL to SQLAlchemy.
        engine = create_async_engine(
            normalize_database_url(settings.database_url), pool_pre_ping=True
        )
    except Exception as exc:  # bad URL, missing driver, ...
        log.warning("db_unavailable", error=repr(exc))
        return None

    last_exc: Exception | None = None
    for attempt, timeout_s in enumerate(_DB_CONNECT_TIMEOUTS_S, start=1):
        try:
            async with asyncio.timeout(timeout_s):
                async with engine.connect() as conn:
                    await conn.execute(text("SELECT 1"))
            return engine
        except Exception as exc:  # connection refused, cold-start timeout, ...
            last_exc = exc
            if attempt < len(_DB_CONNECT_TIMEOUTS_S):
                log.warning(
                    "db_connect_retry",
                    attempt=attempt,
                    next_timeout_s=_DB_CONNECT_TIMEOUTS_S[attempt],
                    error=repr(exc),
                )
                await asyncio.sleep(_DB_CONNECT_BACKOFF_S[attempt - 1])
    # repr(), not str(): asyncio TimeoutError stringifies to "", which hid
    # the cause of a live failure behind an empty error field.
    log.warning("db_unavailable", error=repr(last_exc))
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
        log.warning("redis_unavailable", error=repr(exc))
        if client is not None:
            with suppress(Exception):
                await client.aclose()
        return None


async def _restore_customer_repos(
    app: FastAPI,
) -> dict[str, dict[str, customer_repos.IngestedRepo]]:
    """Rebuild the per-customer repo store after a (re)start.

    Layers, in priority order (later layers only fill gaps):
    1. the persistent registry (Postgres in production): each row's
       stored index payload rebuilds the searchable index in memory —
       no re-clone, no network;
    2. rows without an index payload (legacy) and disk-registry
       entries are restored from the on-disk saved index when present;
    3. anything still missing is re-cloned + re-indexed from its
       registered public URL, so search works again without the
       customer re-submitting.
    """
    from pathlib import Path

    from packages.code_intelligence import RepoIndex

    store: persistence.StoreFacade = app.state.usage_store
    restored: dict[str, dict[str, customer_repos.IngestedRepo]] = {}
    workspace = Path(settings.customer_workspace_root)

    def _add(record_customer: str, repo: customer_repos.IngestedRepo) -> None:
        restored.setdefault(record_customer, {})[repo.repo_id] = repo

    needs_reclone: list[persistence.RepoRecord] = []
    for record in await asyncio.to_thread(store.load_repos):
        root = workspace / record.customer_id / record.repo_id
        if record.index_json:
            try:
                index = RepoIndex.loads(record.index_json)
            except ValueError:
                log.warning("customer_repo_index_payload_unreadable", repo_id=record.repo_id)
                needs_reclone.append(record)
                continue
            _add(
                record.customer_id,
                customer_repos.IngestedRepo(
                    repo_id=record.repo_id,
                    git_url=record.git_url,
                    root=root,
                    size_bytes=record.size_bytes,
                    index=index,
                    source=record.source,
                ),
            )
        else:
            needs_reclone.append(record)

    # Disk layer fills gaps (repos ingested while the DB was down, or
    # deployments running without a database at all).
    for customer_id, repos in customer_repos.restore_from_disk(workspace).items():
        for repo_id, repo in repos.items():
            if repo_id not in restored.get(customer_id, {}):
                _add(customer_id, repo)
    needs_reclone = [r for r in needs_reclone if r.repo_id not in restored.get(r.customer_id, {})]

    for record in needs_reclone:
        try:
            repo = await asyncio.to_thread(
                customer_repos.ingest_repo,
                git_url=record.git_url,
                customer_id=record.customer_id,
                workspace_root=workspace,
                max_repo_bytes=settings.ingest_max_repo_bytes,
                clone_timeout_seconds=settings.ingest_clone_timeout_seconds,
            )
        except Exception as exc:  # one bad repo must not block startup
            log.warning("customer_repo_reclone_failed", repo_id=record.repo_id, error=repr(exc))
            continue
        _add(record.customer_id, repo)
        store.save_repo(
            persistence.record_for_repo(
                record.customer_id,
                repo.repo_id,
                repo.git_url,
                repo.index,
                repo.size_bytes,
                source=record.source,
            )
        )

    if restored:
        log.info(
            "customer_repos_restored",
            customers=len(restored),
            repos=sum(len(v) for v in restored.values()),
        )
    return restored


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
    # Final stage: persistent store (repo registry + quota counters) and
    # restoration of customer repos ingested before this (re)start.
    app.state.usage_store = await asyncio.to_thread(persistence.build_store, settings)
    # Customer accounts share the usage store's backend (one DB engine).
    app.state.user_store = persistence.UserStoreFacade(app.state.usage_store.backend)
    # Audit H-2: rewrite any legacy plaintext GitHub Connect tokens
    # encrypted at rest. Best-effort — a failure is logged and boot
    # continues; reads still understand the legacy form.
    try:
        migrated = await asyncio.to_thread(app.state.user_store.migrate_github_connection_tokens)
        if migrated:
            log.info("github_connection_tokens_migrated", count=migrated)
    except Exception as exc:
        log.warning("github_connection_token_migration_failed", error=repr(exc))
    app.state.customer_repos = await _restore_customer_repos(app)
    # Phase 1 task surface (Technical Spec V3): build the task store over
    # the shared backend and run the R7 sweep — tasks stranded in
    # transient states by the previous process fail honestly as
    # interrupted_by_restart rather than hanging forever.
    try:
        from datetime import UTC, datetime, timedelta

        from apps.api.core.task_store import TaskStore

        app.state.task_store = TaskStore(app.state.usage_store.backend)
        stale_before = (datetime.now(UTC) - timedelta(minutes=30)).strftime(
            "%Y-%m-%dT%H:%M:%S+00:00"
        )
        swept = await asyncio.to_thread(
            app.state.task_store.fail_stale_tasks, stale_before_iso=stale_before
        )
        if swept:
            log.info("phase1_stale_tasks_failed", count=swept)
    except Exception as exc:
        log.warning("phase1_task_store_init_failed", error=repr(exc))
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
    if getattr(app.state, "usage_store", None) is not None:
        app.state.usage_store.close()
    app.state.usage_store = None
    app.state.user_store = None
    app.state.code_index = None
    app.state.customer_repos = {}


def create_app() -> FastAPI:
    # Production secret guard (audit H-1, the guard Skyline got in its
    # Phase 9): the session secret signs customer JWTs, TOTP challenges
    # and OAuth state, and its placeholder default is public knowledge
    # (it ships in this repo). In production mode the app refuses to
    # boot with the default or a too-short secret rather than run with
    # forgeable sessions. Development/test behaviour is unchanged.
    if settings.is_production:
        secret_error = production_secret_error(settings.secret_key)
        if secret_error is not None:
            raise RuntimeError(
                f"Refusing to start in production: {secret_error}. "
                "Set SECRET_KEY to a long random value in the host's "
                "environment (e.g. Render → aethermind-api → Environment)."
            )
        debug_error = production_debug_error(settings.app_debug)
        if debug_error is not None:
            raise RuntimeError(
                f"Refusing to start in production: {debug_error}. "
                "Set APP_DEBUG=false in the host's environment "
                "(e.g. Render → aethermind-api → Environment)."
            )

    app = FastAPI(
        title=settings.app_name,
        debug=settings.app_debug,
        lifespan=lifespan,
    )

    # API protection for /v1/* (see apps.api.core.security). Middleware runs
    # in the reverse of the order added, so the effective request order is:
    # security headers (outermost, so every response — including CORS
    # preflight and error responses — carries them) -> CORS (so even
    # 401/429 responses carry CORS headers) -> rate limit (throttles by
    # key/IP before auth work) -> API-key auth.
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
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "X-API-Key", "Authorization"],
        expose_headers=[
            "X-Quota-Tier",
            "X-Quota-Period",
            "X-Quota-Searches-Used",
            "X-Quota-Searches-Limit",
            "X-Quota-Searches-Remaining",
            "X-Quota-Generations-Used",
            "X-Quota-Generations-Limit",
            "X-Quota-Generations-Remaining",
        ],
    )
    app.add_middleware(SecurityHeadersMiddleware)
    warn_if_auth_disabled(settings.api_auth_enabled)

    app.include_router(health_router)
    app.include_router(generate_router)
    app.include_router(search_router)
    app.include_router(repos_router)
    app.include_router(agent_router)
    app.include_router(usage_router)
    app.include_router(auth_router)
    app.include_router(oauth_router)
    app.include_router(github_connect_router)
    app.include_router(billing_router)
    app.include_router(admin_router)
    app.include_router(projects_router)
    app.include_router(tasks_router)
    app.include_router(lab_router)
    app.include_router(plugins_router)
    app.include_router(voice_router)
    app.include_router(assistant_router)

    return app


app = create_app()
