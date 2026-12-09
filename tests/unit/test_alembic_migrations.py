"""Alembic chain (Technical Spec V3 §4): upgrade head on a scratch
database produces exactly the SQLAlchemy metadata schema; every
revision downgrades cleanly. Production databases are STAMPED at
0001, never upgraded through it — that is an operator procedure
(docs/deployment.md), not something this test performs.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config

ROOT = Path(__file__).resolve().parents[2]

EXPECTED_TABLES = {
    # 0001 baseline (pre-Phase-1)
    "users", "oauth_identities", "user_totp", "user_session_state",
    "password_reset_tokens", "user_api_keys", "api_usage", "customer_repos",
    "github_connections", "agent_push_log", "payment_transactions",
    "user_subscriptions",
    # 0002 Phase 1 object model
    "projects", "project_repositories", "sessions", "tasks", "plans",
    "approvals", "tool_executions", "file_changes", "test_runs", "models",
    "memory_records", "idempotency_keys",
    # 0003
    "audit_events",
    # 0005 Phase 2
    "task_workspaces", "checkpoints",
    # 0006 Architecture Intelligence (Rev 2.0 Capability 1)
    "architecture_snapshots", "code_symbols", "dependency_edges",
    "architecture_jobs",
    # 0010 Change Impact Analysis (Rev 2.0 Capability 5)
    "impact_reports",
    # 0011 Visual Testing Intelligence (Rev 2.0 Capability 6)
    "visual_test_runs",
    # 0012 Specialist Agents (Rev 2.0 Capability 8)
    "agent_definitions", "agent_assignments",
    # 0013 Email verification (v1 launch)
    "email_verification_tokens",
    # 0014 Engineering Lab (Rev 2.0 Capability 9)
    "lab_experiments",
    # 0015 SDK & Plugin Ecosystem (Rev 2.0 Capability 10)
    "plugin_registrations", "plugin_permissions",
}


def _config(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    monkeypatch.setenv("ALEMBIC_DATABASE_URL", f"sqlite:///{db_path}")
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    return cfg


def _tables(db_path: Path) -> set[str]:
    conn = sqlite3.connect(db_path)
    try:
        return {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
    finally:
        conn.close()


def test_upgrade_head_matches_metadata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "scratch.db"
    cfg = _config(db, monkeypatch)
    command.upgrade(cfg, "head")
    tables = _tables(db)
    assert tables >= EXPECTED_TABLES
    assert tables - EXPECTED_TABLES == {"alembic_version"}

    # Column-level parity for the Phase 1 tables against the metadata.
    from apps.api.core import persistence, task_store  # noqa: F401

    conn = sqlite3.connect(db)
    try:
        for name in EXPECTED_TABLES - {
            "users", "oauth_identities", "user_totp", "user_session_state",
            "password_reset_tokens", "user_api_keys", "api_usage", "customer_repos",
            "github_connections", "agent_push_log", "payment_transactions",
            "user_subscriptions", "email_verification_tokens",
        }:
            db_columns = {row[1] for row in conn.execute(f"PRAGMA table_info({name})")}
            meta_columns = {c.name for c in task_store._TABLES[name].columns}
            assert db_columns == meta_columns, name
    finally:
        conn.close()

    # 0004 seeded the model catalogue.
    conn = sqlite3.connect(db)
    try:
        rows = conn.execute("SELECT provider, model_id, is_default FROM models").fetchall()
    finally:
        conn.close()
    assert ("openrouter", "nvidia/nemotron-3-ultra-550b-a55b:free", 1) in rows
    assert ("local", "aethermind-custom-transformer", 0) in rows


def test_downgrades_are_clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "scratch.db"
    cfg = _config(db, monkeypatch)
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0001")
    tables = _tables(db)
    assert "tasks" not in tables and "audit_events" not in tables and "models" not in tables
    assert "users" in tables  # baseline survives downgrading the Phase 1 revisions
    command.downgrade(cfg, "base")
    assert _tables(db) == {"alembic_version"}
    # And the chain still upgrades cleanly afterwards (idempotent seed).
    command.upgrade(cfg, "head")
    assert _tables(db) >= EXPECTED_TABLES
