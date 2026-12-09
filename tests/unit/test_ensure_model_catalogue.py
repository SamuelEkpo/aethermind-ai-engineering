"""Regression tests for the 2026-12-09 live-verification findings.

Production runs PERSISTENCE_DDL_MODE=ensure, where Alembic never
runs — but the model catalogue lived only in Alembic data migrations
(0004/0007/0008/0009). An ensure-mode database therefore had no
registry rows at all: the five OpenRouter free models of migration
0009 were unroutable, and ``GET /v1/models`` — which additionally
built its router WITHOUT the task store, so runtime-registered
backends never described — listed only the OpenRouter external
model even while the Gemini adapter served ``/v1/generate``.

These tests reproduce that production configuration (ensure mode +
provider key present + empty database) and prove the catalogue seed
(``_ensure_model_catalogue``), its equivalence with the migrations,
and the fixed models endpoint.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from alembic import command
from alembic.config import Config
from apps.api import main as api_main
from apps.api.core import persistence, routing
from apps.api.core.config import settings
from apps.api.core.persistence import _ensure_model_catalogue
from apps.api.core.task_store import TaskStore, models_table
from fastapi.testclient import TestClient
from packages.model_router import OPENROUTER_BASE_URL, GeminiBackend, OpenRouterBackend
from sqlalchemy import create_engine, text

ROOT = Path(__file__).resolve().parents[2]
NEMOTRON = "nvidia/nemotron-3-ultra-550b-a55b:free"
FREE_FIVE = [
    "meta/muse-ember-1.1:free",
    "particle-ai/particle-1:free",
    "recursive/flint-v1.1:free",
    "nvidia/nemotron-3.5-lightning:free",
    "google/gemma-4-31b-it:free",
]

_MODEL_COLUMNS = (
    "id, provider, model_id, display_name, capabilities_json, is_default,"
    " enabled, status, context_window, pricing_json, version, created_at, updated_at"
)


def _models_engine(tmp_path: Path) -> Any:
    engine = create_engine(f"sqlite:///{tmp_path / 'models.db'}")
    models_table.create(engine)
    return engine


def _all_rows(engine: Any) -> list[tuple[Any, ...]]:
    with engine.connect() as conn:
        return [
            tuple(row)
            for row in conn.execute(
                text(f"SELECT {_MODEL_COLUMNS} FROM models ORDER BY provider, model_id")
            )
        ]


# ----------------------------------------------------------------------
# The ensure-mode seed
# ----------------------------------------------------------------------


def test_ensure_seed_populates_empty_catalogue(tmp_path: Path) -> None:
    engine = _models_engine(tmp_path)
    with engine.begin() as conn:
        _ensure_model_catalogue(conn)
    rows = _all_rows(engine)
    assert len(rows) == 16
    by_id = {(row[1], row[2]): row for row in rows}
    # The operative OpenRouter rows: the default plus the free five.
    nemotron = by_id[("openrouter", NEMOTRON)]
    assert nemotron[5] == 1 and nemotron[6] == 1 and nemotron[7] == "active"
    for slug in FREE_FIVE:
        row = by_id[("openrouter", slug)]
        assert row[6] == 1 and row[7] == "active"
    # Direct-adapter rows stay unavailable in the data (runtime resolves).
    for provider, model_id in [
        ("google", "gemini-3.8-flash"),
        ("google", "gemini-3.5-flash-lite"),
        ("google", "gemini-2.5-pro"),
        ("groq", "openai/gpt-oss-120b"),
    ]:
        row = by_id[(provider, model_id)]
        assert row[6] == 0 and row[7] == "unavailable"


def test_ensure_seed_is_idempotent_and_preserves_operator_state(tmp_path: Path) -> None:
    engine = _models_engine(tmp_path)
    with engine.begin() as conn:
        _ensure_model_catalogue(conn)
        # An operator veto + rename after the first seed.
        conn.execute(
            text(
                "UPDATE models SET status = 'disabled', display_name = 'Operator name'"
                " WHERE provider = 'google' AND model_id = 'gemini-3.8-flash'"
            )
        )
        _ensure_model_catalogue(conn)
    rows = _all_rows(engine)
    assert len(rows) == 16  # no duplicates on re-run
    vetoed = next(row for row in rows if row[2] == "gemini-3.8-flash")
    assert vetoed[7] == "disabled" and vetoed[3] == "Operator name"


def test_ensure_seed_is_a_noop_in_migrations_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "persistence_ddl_mode", "migrations")
    engine = _models_engine(tmp_path)
    with engine.begin() as conn:
        _ensure_model_catalogue(conn)
    assert _all_rows(engine) == []


def test_ensure_seed_tolerates_missing_table(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'empty.db'}")
    with engine.begin() as conn:
        _ensure_model_catalogue(conn)  # no models table: no-op, no raise


def test_ensure_seed_matches_migrations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The ensure seed's net effect equals Alembic head, row for row."""
    migrated = tmp_path / "migrated.db"
    monkeypatch.setenv("ALEMBIC_DATABASE_URL", f"sqlite:///{migrated}")
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    command.upgrade(cfg, "head")
    conn = sqlite3.connect(migrated)
    try:
        migrated_rows = conn.execute(
            f"SELECT {_MODEL_COLUMNS} FROM models ORDER BY provider, model_id"
        ).fetchall()
    finally:
        conn.close()

    engine = _models_engine(tmp_path)
    with engine.begin() as conn:
        _ensure_model_catalogue(conn)
    assert _all_rows(engine) == [tuple(row) for row in migrated_rows]


# ----------------------------------------------------------------------
# The production configuration, end to end through the API
# ----------------------------------------------------------------------


def _gemini_ok_client(captured: dict[str, Any]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["key"] = request.headers.get("x-goog-api-key")
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": "pong"}]}, "finishReason": "STOP"}],
                "usageMetadata": {
                    "promptTokenCount": 3,
                    "candidatesTokenCount": 1,
                    "totalTokenCount": 4,
                },
                "modelVersion": "gemini-3.5-flash-lite",
            },
        )

    return httpx.Client(transport=httpx.MockTransport(handler))


def _openrouter_client() -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": " external"}}],
                "usage": {"prompt_tokens": 2, "completion_tokens": 1},
            },
        )

    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.fixture()
def prod_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[TestClient, dict[str, Any]]]:
    """The production shape: ensure-mode DB backend (catalogue seeded
    by boot), GEMINI_API_KEY configured, OpenRouter external slot."""
    backend = persistence.DatabaseBackend(f"sqlite+aiosqlite:///{tmp_path / 'prod.db'}")
    store = TaskStore(backend)
    captured: dict[str, Any] = {}

    real_gemini = GeminiBackend

    def fake_gemini(model: str, **kwargs: Any) -> GeminiBackend:
        kwargs.pop("client", None)
        return real_gemini(model, client=_gemini_ok_client(captured), **kwargs)

    monkeypatch.setattr(routing, "GeminiBackend", fake_gemini)
    monkeypatch.setattr(settings, "gemini_api_key", "test-gemini-key")
    monkeypatch.setattr(settings, "groq_api_key", None)
    monkeypatch.setattr(settings, "external_llm_base_url", OPENROUTER_BASE_URL)
    monkeypatch.setattr(settings, "external_llm_model", NEMOTRON)
    monkeypatch.setattr(settings, "external_llm_api_key", "test-openrouter-key")
    with TestClient(api_main.create_app()) as client:
        client.app.state.task_store = store
        client.app.state.external_backend = OpenRouterBackend(
            NEMOTRON, api_key="<redacted>", client=_openrouter_client()
        )
        yield client, captured
    backend.close()


def test_models_endpoint_lists_catalogue_and_keyed_adapters(
    prod_client: tuple[TestClient, dict[str, Any]],
) -> None:
    client, _captured = prod_client
    response = client.get("/v1/models")
    assert response.status_code == 200
    entries = {entry["name"]: entry for entry in response.json()["models"]}

    # Key-gated Gemini backends list as live (active), not unavailable.
    for model_id in ("gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-2.5-pro"):
        assert entries[model_id]["provider"] == "google"
        assert entries[model_id]["status"] == "active"
    # The seeded OpenRouter free five list and are active.
    for slug in FREE_FIVE:
        assert entries[slug]["provider"] == "openrouter"
        assert entries[slug]["status"] == "active"
    # The configured default is unchanged.
    assert entries[NEMOTRON]["is_default"] is True
    assert entries["external"]["provider"] == "openrouter"
    # Catalogue-only rows remain visible with their honest status:
    # Groq (no key configured) and the adapter-pending providers.
    assert entries["openai/gpt-oss-120b"]["status"] == "unavailable"
    assert entries["gpt-4o"]["status"] == "unavailable"
    # Listing must not have flipped any catalogue row's default flag.
    store: TaskStore = client.app.state.task_store
    defaults = [row.model_id for row in store.list_models() if row.is_default]
    assert defaults == [NEMOTRON]


def test_generate_routes_to_gemini_when_keyed(
    prod_client: tuple[TestClient, dict[str, Any]],
) -> None:
    client, captured = prod_client
    response = client.post(
        "/v1/generate",
        json={"prompt": "Say pong", "max_new_tokens": 8, "model": "gemini-3.5-flash-lite"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["completion"] == "pong"
    assert data["model"] == "gemini-3.5-flash-lite"
    # The request really went to the Gemini adapter with the configured key.
    assert captured["key"] == "test-gemini-key"
    assert "generativelanguage.googleapis.com" in captured["url"]
    assert "gemini-3.5-flash-lite" in captured["url"]


def test_router_registers_free_five_and_gemini_but_not_groq_without_key(
    prod_client: tuple[TestClient, dict[str, Any]],
) -> None:
    client, _captured = prod_client
    store: TaskStore = client.app.state.task_store
    router = routing.build_router(client.app, settings, store=store)
    for slug in FREE_FIVE:
        assert slug in router.names
    assert "gemini-3.8-flash" in router.names
    assert "gemini-2.5-pro" in router.names
    assert "openai/gpt-oss-120b" not in router.names  # no GROQ_API_KEY


def test_gemini_backend_uses_dedicated_timeout(
    prod_client: tuple[TestClient, dict[str, Any]],
) -> None:
    client, _captured = prod_client
    store: TaskStore = client.app.state.task_store
    router = routing.build_router(client.app, settings, store=store)
    backend = router._backends["gemini-3.8-flash"].backend
    assert isinstance(backend, GeminiBackend)
    assert backend._timeout == settings.gemini_timeout == 120.0
