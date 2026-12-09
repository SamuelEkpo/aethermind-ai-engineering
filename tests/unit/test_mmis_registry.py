"""Batch M-A tests: MT2 operative registry + MT3 traceability wiring.

Covers: capability normalization, the eligibility/default rules, the
registry-driven router composition (disabled/unavailable models cannot
be selected), migration 0007's schema + seed, plan rows persisting the
serving provider/model, and the /v1/models provider label being derived
from the actual backend. No network, no live keys — MockTransport and
in-memory stores only.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from alembic import command
from alembic.config import Config
from apps.api import main as api_main
from apps.api.core import model_registry, persistence
from apps.api.core.config import Settings, settings
from apps.api.core.customer_repos import IngestedRepo
from apps.api.core.routing import build_external_backend, build_router, planning_pin
from apps.api.core.task_store import TaskStore
from apps.api.routes import tasks as tasks_routes
from fastapi import FastAPI
from fastapi.testclient import TestClient
from packages.code_intelligence import RepoIndex
from packages.model_router import (
    GenerationResult,
    OpenAICompatibleBackend,
    OpenRouterBackend,
    UnknownBackendError,
)

NOW = "2026-12-09T00:00:00+00:00"
OWNER = "user-1"
ROOT = Path(__file__).resolve().parents[2]

APP_PY = "def add(a, b):\n    return a + b\n"
VALID_DIFF = """--- a/app.py
+++ b/app.py
@@ -1,2 +1,2 @@
 def add(a, b):
-    return a + b
+    return a + b  # addition
"""
PLAN_JSON = json.dumps(
    {
        "summary": "Annotate add().",
        "steps": [{"id": "s1", "title": "Patch", "detail": ""}],
        "actions": [],
        "patches": [{"path": "app.py", "diff": VALID_DIFF, "summary": "comment"}],
    }
)


def _model_row(
    provider: str,
    model_id: str,
    *,
    status: str = "active",
    enabled: int = 1,
    is_default: int = 0,
    capabilities: str = '{"text": true}',
) -> dict[str, Any]:
    return {
        "id": f"{provider}:{model_id}",
        "provider": provider,
        "model_id": model_id,
        "display_name": model_id,
        "capabilities_json": capabilities,
        "is_default": is_default,
        "enabled": enabled,
        "status": status,
        "created_at": NOW,
        "updated_at": NOW,
    }


def _store_with(rows: list[dict[str, Any]]) -> TaskStore:
    store = TaskStore(persistence.InMemoryBackend())
    for row in rows:
        store.upsert_model(row)
    return store


# ----------------------------------------------------------------------
# Capability normalization + registry rules
# ----------------------------------------------------------------------


def test_normalize_capabilities_shapes() -> None:
    legacy = model_registry.normalize_capabilities('{"task_types": ["generate", "planning"]}')
    assert legacy == {
        "text": True,
        "vision": False,
        "toolCalling": False,
        "structuredOutput": False,
        "streaming": False,
    }
    modern = model_registry.normalize_capabilities(
        '{"text": true, "vision": true, "toolCalling": 1, "streaming": false, "bogus": true}'
    )
    assert modern["vision"] is True
    assert modern["toolCalling"] is True
    assert "bogus" not in modern
    garbage = model_registry.normalize_capabilities("not json")
    assert garbage["text"] is True  # degrades to text-only, never raises


def test_eligibility_and_default_rules() -> None:
    store = _store_with(
        [
            _model_row("openrouter", "slug-a", is_default=1),
            _model_row("openrouter", "slug-b", status="disabled", enabled=0),
            _model_row("openai", "gpt-4o", status="unavailable", enabled=0),
        ]
    )
    eligible = model_registry.eligible_models(store)
    assert [row.model_id for row in eligible] == ["slug-a"]
    default = model_registry.resolve_default(store)
    assert default is not None and default.model_id == "slug-a"

    # Disabling the default leaves no eligible default at all.
    store.upsert_model(_model_row("openrouter", "slug-a", status="disabled", enabled=0))
    assert model_registry.resolve_default(store) is None


# ----------------------------------------------------------------------
# Router composition from the registry (MT2 operativeness)
# ----------------------------------------------------------------------


def _settings() -> Settings:
    return Settings(
        _env_file=None,
        external_llm_base_url="https://openrouter.ai/api/v1",
        external_llm_model="slug-a",
        external_llm_api_key="k",
        external_llm_timeout=5.0,
    )


def _app(store: TaskStore, external: Any) -> FastAPI:
    app = FastAPI()
    app.state.engine = None
    app.state.external_backend = external
    app.state.task_store = store
    return app


def _ok_client() -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "slug-a",
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_router_registers_only_eligible_registry_models() -> None:
    cfg = _settings()
    store = _store_with(
        [
            _model_row("openrouter", "slug-a", is_default=1),
            _model_row("openrouter", "slug-b", status="disabled", enabled=0),
            _model_row("openrouter", "slug-c", status="unavailable", enabled=0),
            _model_row("openai", "gpt-4o", status="unavailable", enabled=0),
        ]
    )
    built = build_external_backend(cfg)
    assert isinstance(built, OpenRouterBackend)
    built.close()
    external = OpenRouterBackend("slug-a", api_key="k", client=_ok_client())
    app = _app(store, external)
    router = build_router(app, cfg, store=store)

    assert "external" in router.names
    assert "slug-a" in router.names  # eligible registry model, aliased
    assert "slug-b" not in router.names  # disabled cannot be selected
    assert "slug-c" not in router.names  # unavailable cannot be selected
    assert "gpt-4o" not in router.names  # no adapter yet (MT4)

    from packages.model_router import GenerationRequest

    with pytest.raises(UnknownBackendError):
        router.generate_request(GenerationRequest.from_prompt("hi"), model="slug-b")
    result = router.generate_request(GenerationRequest.from_prompt("hi"), model="slug-a")
    assert result.provider == "openrouter"
    assert result.model_id == "slug-a"

    # The planning pin follows the registry default…
    assert planning_pin(app, router) == "slug-a"
    # …and falls back to the historical pin when it is disabled.
    store.upsert_model(_model_row("openrouter", "slug-a", status="disabled", enabled=0))
    assert planning_pin(app, router) == "external"


def test_build_external_backend_labels_only_real_openrouter() -> None:
    generic = build_external_backend(
        Settings(
            _env_file=None, external_llm_base_url="http://llm.local/v1", external_llm_model="m"
        )
    )
    assert type(generic) is OpenAICompatibleBackend
    assert generic.provider is None  # type: ignore[union-attr]


# ----------------------------------------------------------------------
# Migration 0007
# ----------------------------------------------------------------------


def _alembic_config(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    monkeypatch.setenv("ALEMBIC_DATABASE_URL", f"sqlite:///{db_path}")
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    return cfg


def test_migration_0007_schema_seed_and_downgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "scratch.db"
    cfg = _alembic_config(db, monkeypatch)
    command.upgrade(cfg, "head")
    conn = sqlite3.connect(db)
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(models)")}
        assert {"status", "context_window", "pricing_json", "version"} <= columns
        rows = {
            (provider, model_id): (status, enabled, caps)
            for provider, model_id, status, enabled, caps in conn.execute(
                "SELECT provider, model_id, status, enabled, capabilities_json FROM models"
            )
        }
    finally:
        conn.close()
    # The four approved providers are catalogued but unselectable.
    for provider, model_id in (
        ("openai", "gpt-4o"),
        ("anthropic", "claude-sonnet-4-5"),
        ("google", "gemini-2.5-pro"),
        ("xai", "grok-4"),
    ):
        status, enabled, _caps = rows[(provider, model_id)]
        assert status == "unavailable" and enabled == 0
    # Legacy rows migrated to the MMIS-002 capability shape.
    local_caps = json.loads(rows[("local", "aethermind-custom-transformer")][2])
    assert local_caps == {
        "text": True,
        "vision": False,
        "toolCalling": False,
        "structuredOutput": False,
        "streaming": False,
    }
    free_caps = json.loads(rows[("openrouter", "nvidia/nemotron-3-ultra-550b-a55b:free")][2])
    assert free_caps["text"] is True and free_caps["toolCalling"] is True
    assert rows[("openrouter", "nvidia/nemotron-3-ultra-550b-a55b:free")][0] == "active"

    command.downgrade(cfg, "0006")
    conn = sqlite3.connect(db)
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(models)")}
        assert "status" not in columns and "context_window" not in columns
        remaining = conn.execute("SELECT COUNT(*) FROM models").fetchone()[0]
        legacy = conn.execute(
            "SELECT capabilities_json FROM models WHERE provider = 'local'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert remaining == 2  # only the 0004 rows survive the downgrade
    assert json.loads(legacy) == {"task_types": ["generate"]}


# ----------------------------------------------------------------------
# Traceability: plan rows persist the serving identity (MT3)
# ----------------------------------------------------------------------


def _repo(tmp_path: Path) -> IngestedRepo:
    (tmp_path / "app.py").write_text(APP_PY, encoding="utf-8")
    index = RepoIndex.build(tmp_path)
    return IngestedRepo(
        repo_id="repo-1",
        git_url="https://example.com/r.git",
        root=tmp_path,
        size_bytes=64,
        index=index,
        source="public",
    )


def _task(store: TaskStore) -> Any:
    store.create_project(
        {
            "id": "p1",
            "owner_user_id": OWNER,
            "name": "P",
            "description": None,
            "default_runtime": "cloud",
            "status": "active",
            "created_at": NOW,
            "updated_at": NOW,
        }
    )
    store.create_session(
        {
            "id": "s1",
            "project_id": "p1",
            "owner_user_id": OWNER,
            "title": None,
            "status": "active",
            "created_at": NOW,
            "updated_at": NOW,
        }
    )
    return store.create_task(
        {
            "id": "t1",
            "session_id": "s1",
            "project_id": "p1",
            "repository_id": "l1",
            "owner_user_id": OWNER,
            "description": "Annotate add()",
            "status": "created",
            "current_plan_id": None,
            "failure_reason": None,
            "created_at": NOW,
            "updated_at": NOW,
        }
    )


def test_planning_job_persists_model_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = TaskStore(persistence.InMemoryBackend())
    task = _task(store)
    repo = _repo(tmp_path)
    monkeypatch.setattr(
        tasks_routes,
        "_model_complete",
        lambda _app, _prompt: GenerationResult(
            completion=PLAN_JSON, provider="openrouter", model_id="slug-a"
        ),
    )
    app = SimpleNamespace(state=SimpleNamespace(task_store=store))
    usage_store = SimpleNamespace(increment_usage=lambda *args: None)
    asyncio.run(
        tasks_routes._run_planning_job(
            store=store,
            task=task,
            repo=repo,
            app=app,
            usage_store=usage_store,
            customer_id="cust-1",
        )
    )
    updated = store.get_task(OWNER, "t1")
    assert updated is not None and updated.current_plan_id is not None
    plan = store.get_plan(OWNER, updated.current_plan_id)
    assert plan is not None
    # The audit's headline defect, closed: model_provider is the serving
    # provider from the gateway result, not a permanent None.
    assert plan.model_provider == "openrouter"
    assert plan.model_id == "slug-a"


# ----------------------------------------------------------------------
# /v1/models: provider label derived from the backend (MT3)
# ----------------------------------------------------------------------


@pytest.fixture()
def models_client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(api_main, "_try_load_engine", lambda: None)
    monkeypatch.setattr(api_main, "build_external_backend", lambda _settings: None)
    monkeypatch.setattr(settings, "external_fallback", False)
    with TestClient(api_main.create_app()) as client:
        client.app.state.task_store = TaskStore(persistence.InMemoryBackend())
        yield client


def _models_by_name(client: TestClient) -> dict[str, dict[str, Any]]:
    response = client.get("/v1/models")
    assert response.status_code == 200
    return {entry["name"]: entry for entry in response.json()["models"]}


def test_models_endpoint_labels_openrouter_backend(models_client: TestClient) -> None:
    models_client.app.state.external_backend = OpenRouterBackend("slug-a", client=_ok_client())
    entries = _models_by_name(models_client)
    assert entries["external"]["provider"] == "openrouter"
    assert entries["external"]["status"] == "active"


def test_models_endpoint_does_not_mislabel_generic_backend(
    models_client: TestClient,
) -> None:
    models_client.app.state.external_backend = OpenAICompatibleBackend(
        "http://llm.local/v1", "m1", client=_ok_client()
    )
    entries = _models_by_name(models_client)
    # The pre-MT3 code hardcoded "openrouter" here; the label now comes
    # from the backend itself, and a generic endpoint is not OpenRouter.
    assert entries["external"]["provider"] == "external"


def test_models_endpoint_lists_registry_only_rows(models_client: TestClient) -> None:
    store: TaskStore = models_client.app.state.task_store
    store.upsert_model(_model_row("openai", "gpt-4o", status="unavailable", enabled=0))
    entries = _models_by_name(models_client)
    assert entries["gpt-4o"]["provider"] == "openai"
    assert entries["gpt-4o"]["status"] == "unavailable"
    assert entries["gpt-4o"]["context_window"] is None
