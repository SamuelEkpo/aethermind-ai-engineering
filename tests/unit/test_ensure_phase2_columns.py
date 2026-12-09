"""Regression test for the 2026-12-09 live-verification finding.

Production runs PERSISTENCE_DDL_MODE=ensure, where ``create_all``
never alters an existing table. The production ``tasks`` table
predates Phase 2, so it lacked migration 0005's ``kind`` column (and
``file_changes`` lacked ``applied_diff``): every task read/write 500'd
and Project DNA refresh silently degraded. ``_ensure_phase2_columns``
is the startup repair, mirroring the 0007 registry-columns hook.
"""

from __future__ import annotations

import sqlite3

from apps.api.core.persistence import _ensure_phase2_columns
from sqlalchemy import create_engine, text
from sqlalchemy import inspect as sa_inspect

_OLD_SCHEMA = """
CREATE TABLE tasks (
    id VARCHAR(36) PRIMARY KEY,
    session_id VARCHAR(36) NOT NULL,
    status VARCHAR(32) NOT NULL
);
CREATE TABLE file_changes (
    id VARCHAR(36) PRIMARY KEY,
    task_id VARCHAR(36) NOT NULL,
    path TEXT NOT NULL
);
INSERT INTO tasks (id, session_id, status) VALUES ('t1', 's1', 'created');
INSERT INTO file_changes (id, task_id, path) VALUES ('f1', 't1', 'src/x.py');
"""


def _engine_with_old_schema(tmp_path):  # type: ignore[no-untyped-def]
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.executescript(_OLD_SCHEMA)
    conn.commit()
    conn.close()
    return create_engine(f"sqlite:///{db}")


def test_ensure_phase2_columns_repairs_pre_phase2_schema(tmp_path) -> None:  # type: ignore[no-untyped-def]
    engine = _engine_with_old_schema(tmp_path)
    with engine.begin() as conn:
        _ensure_phase2_columns(conn)
    inspector = sa_inspect(engine)
    task_cols = {c["name"] for c in inspector.get_columns("tasks")}
    change_cols = {c["name"] for c in inspector.get_columns("file_changes")}
    assert "kind" in task_cols
    assert "applied_diff" in change_cols
    with engine.connect() as conn:
        # Pre-existing rows survive, with the migration's default applied.
        row = conn.execute(text("SELECT kind FROM tasks WHERE id = 't1'")).one()
        assert row[0] == "feature"
        # The store's read shape (selecting kind / applied_diff) now works.
        conn.execute(text("SELECT applied_diff FROM file_changes WHERE id = 'f1'")).one()


def test_ensure_phase2_columns_is_idempotent(tmp_path) -> None:  # type: ignore[no-untyped-def]
    engine = _engine_with_old_schema(tmp_path)
    with engine.begin() as conn:
        _ensure_phase2_columns(conn)
        _ensure_phase2_columns(conn)  # second run must not raise


def test_ensure_phase2_columns_tolerates_missing_tables(tmp_path) -> None:  # type: ignore[no-untyped-def]
    engine = create_engine(f"sqlite:///{tmp_path / 'empty.db'}")
    with engine.begin() as conn:
        _ensure_phase2_columns(conn)  # no tables at all: no-op
