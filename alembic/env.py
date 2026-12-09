"""Alembic environment (async pattern — the app ships async drivers only).

The URL comes from the application settings (``DATABASE_URL`` env /
``apps.api.core.config``), normalised the same way the API normalises
it, so migrations always run against the database the app would use.
Migrations are written as explicit DDL (frozen at authoring time); the
metadata is used for autogenerate comparisons in tests only.
"""

from __future__ import annotations

import asyncio
import os
from logging.config import fileConfig

from alembic import context
from apps.api.core import persistence, task_store  # noqa: F401  (task_store registers its tables)
from apps.api.core.config import normalize_database_url, settings
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = persistence._metadata


def _url() -> str:
    raw = os.environ.get("ALEMBIC_DATABASE_URL") or settings.database_url
    return normalize_database_url(raw)


def run_migrations_offline() -> None:
    context.configure(
        url=_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    section = config.get_section(config.config_ini_section, {})
    section["sqlalchemy.url"] = _url()
    connectable = async_engine_from_config(section, prefix="sqlalchemy.", poolclass=pool.NullPool)
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    url = _url()
    if "+aiosqlite" in url or "+asyncpg" in url:
        asyncio.run(run_async_migrations())
        return
    # Sync URL (e.g. a plain sqlite file for tests/tooling): run directly.
    from sqlalchemy import create_engine

    connectable = create_engine(url, poolclass=pool.NullPool)
    with connectable.connect() as connection:
        do_run_migrations(connection)
    connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
