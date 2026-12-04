"""DB startup-retry tests for ``_try_init_db``.

Hosted Postgres (Neon free tier) suspends when idle; a cold wake can exceed
one short connect timeout. Startup therefore retries with backoff, but must
still degrade to ``None`` — never crash — when the DB stays unreachable.

tests/conftest.py replaces ``_try_init_db`` with a stub for lifespan tests,
so the real function is captured here at import time, before fixtures run.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
import sqlalchemy.ext.asyncio as sa_asyncio
from apps.api import main as api_main

_REAL_TRY_INIT_DB = api_main._try_init_db


class _FakeConnection:
    def __init__(self, engine: _FakeEngine) -> None:
        self._engine = engine

    async def __aenter__(self) -> _FakeConnection:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def execute(self, _statement: Any) -> None:
        self._engine.attempts += 1
        if self._engine.attempts <= self._engine.failures_before_success:
            # TimeoutError mirrors the live failure: asyncio timeouts raise
            # it and it stringifies to "".
            raise TimeoutError


class _FakeEngine:
    def __init__(self, failures_before_success: int) -> None:
        self.failures_before_success = failures_before_success
        self.attempts = 0
        self.disposed = False

    def connect(self) -> _FakeConnection:
        return _FakeConnection(self)

    async def dispose(self) -> None:
        self.disposed = True


def _patch_engine(monkeypatch: pytest.MonkeyPatch, engine: _FakeEngine) -> None:
    monkeypatch.setattr(sa_asyncio, "create_async_engine", lambda _url, **_kwargs: engine)
    # No real waiting between retries in tests.
    monkeypatch.setattr(api_main, "_DB_CONNECT_BACKOFF_S", (0.0, 0.0, 0.0, 0.0))


def test_init_db_succeeds_after_transient_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _FakeEngine(failures_before_success=2)
    _patch_engine(monkeypatch, engine)

    result = asyncio.run(_REAL_TRY_INIT_DB())

    assert result is engine
    assert engine.attempts == 3
    assert engine.disposed is False


def test_init_db_succeeds_immediately(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _FakeEngine(failures_before_success=0)
    _patch_engine(monkeypatch, engine)

    result = asyncio.run(_REAL_TRY_INIT_DB())

    assert result is engine
    assert engine.attempts == 1


def test_init_db_returns_none_after_retries_exhausted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _FakeEngine(failures_before_success=999)
    _patch_engine(monkeypatch, engine)

    result = asyncio.run(_REAL_TRY_INIT_DB())

    assert result is None
    assert engine.attempts == len(api_main._DB_CONNECT_TIMEOUTS_S)
    assert engine.disposed is True
