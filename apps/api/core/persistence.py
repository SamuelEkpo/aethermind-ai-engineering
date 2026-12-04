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
from dataclasses import dataclass
from datetime import UTC, datetime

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

from apps.api.core.config import Settings, normalize_database_url

log = structlog.get_logger(__name__)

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


@dataclass(frozen=True)
class RepoRecord:
    customer_id: str
    repo_id: str
    git_url: str
    size_bytes: int
    files_indexed: int
    chunks: int
    index_json: str | None


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


# ---------------------------------------------------------------------------
# In-memory backend (local development fallback)
# ---------------------------------------------------------------------------


class InMemoryBackend:
    """Per-process store. Same interface as the database backend."""

    name = "memory"

    def __init__(self) -> None:
        self._repos: dict[tuple[str, str], RepoRecord] = {}
        self._usage: dict[tuple[str, str], dict[str, int]] = {}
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

    def _call(self, coro):  # type: ignore[no-untyped-def]
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return future.result(timeout=self._timeout)

    async def _create_engine(self):  # type: ignore[no-untyped-def]
        from sqlalchemy import text
        from sqlalchemy.ext.asyncio import create_async_engine

        engine = create_async_engine(self._url, pool_pre_ping=True)
        async with engine.begin() as conn:
            await conn.execute(text("SELECT 1"))
            await conn.run_sync(_metadata.create_all)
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
            "updated_at": _now_iso(),
        }
        updates = {k: v for k, v in values.items() if k not in ("customer_id", "repo_id")}
        dialect = self._engine.dialect.name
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

    def close(self) -> None:
        with _suppress():
            self.backend.close()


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
    customer_id: str, repo_id: str, git_url: str, index: RepoIndex, size_bytes: int
) -> RepoRecord:
    return RepoRecord(
        customer_id=customer_id,
        repo_id=repo_id,
        git_url=git_url,
        size_bytes=size_bytes,
        files_indexed=index.stats.files_indexed,
        chunks=index.stats.chunks,
        index_json=index.dumps(),
    )


__all__ = [
    "DatabaseBackend",
    "InMemoryBackend",
    "RepoRecord",
    "StoreFacade",
    "build_store",
    "record_for_repo",
]
