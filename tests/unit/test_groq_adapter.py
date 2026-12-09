"""Groq adapter + expanded OpenRouter free catalogue tests (MMIS-003).

No network and no live keys: every provider call runs on httpx
MockTransport. Covers the Groq adapter's request/response mapping and
provider stamping (``groq``, never ``openrouter``), the normalized
error taxonomy incl. the free-plan 429, key-gated router registration
through the operative registry with the disabled-row veto,
cross-provider fallback (Groq 429 -> Gemini 429 -> OpenRouter
serves), the new OpenRouter free slugs' registration + selectability,
and migration 0009's catalogue facts.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest
from alembic import command
from alembic.config import Config
from apps.api.core import model_registry, persistence
from apps.api.core.config import Settings
from apps.api.core.routing import build_router
from apps.api.core.task_store import TaskStore
from fastapi import FastAPI
from packages.model_router import (
    GROQ_BASE_URL,
    OPENROUTER_BASE_URL,
    BackendAuthError,
    BackendKind,
    ErrorKind,
    GeminiBackend,
    GenerationRequest,
    GroqBackend,
    ModelRouter,
    OpenRouterBackend,
    ProviderError,
    RateLimitedError,
    RoutingPolicy,
    groq_backend,
    register_groq_models,
    register_openrouter_models,
)

NOW = "2026-12-09T00:00:00+00:00"
ROOT = Path(__file__).resolve().parents[2]
GROQ_MODEL = "openai/gpt-oss-120b"
GEMINI_MODEL = "gemini-3.8-flash"
NEMOTRON = "nvidia/nemotron-3-ultra-550b-a55b:free"
NEW_FREE_SLUGS = (
    "meta/muse-ember-1.1:free",
    "particle-ai/particle-1:free",
    "recursive/flint-v1.1:free",
    "nvidia/nemotron-3.5-lightning:free",
    "google/gemma-4-31b-it:free",
)


def _client(handler: Any) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _chat_handler(captured: dict[str, Any], *, served_model: str, text: str = "answer") -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["json"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "model": served_model,
                "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
            },
        )

    return handler


def _status_handler(status: int, headers: dict[str, str] | None = None) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": {"message": "nope"}}, headers=headers or {})

    return handler


def _backend(handler: Any, model: str = GROQ_MODEL) -> GroqBackend:
    return groq_backend(model, api_key="gsk-test", client=_client(handler))


# ----------------------------------------------------------------------
# Request shaping + response mapping + provider stamping
# ----------------------------------------------------------------------


def test_request_shape_and_provider_stamping() -> None:
    captured: dict[str, Any] = {}
    backend = _backend(_chat_handler(captured, served_model=GROQ_MODEL))
    result = backend.generate_request(GenerationRequest.from_prompt("plan this"))
    assert captured["url"] == f"{GROQ_BASE_URL}/chat/completions"
    assert captured["auth"] == "Bearer gsk-test"
    assert captured["json"]["model"] == GROQ_MODEL  # model id passes through verbatim
    # Traceability: the serving provider is groq — never "openrouter".
    assert result.provider == "groq"
    assert result.model_id == GROQ_MODEL
    assert result.completion == "answer"
    assert result.usage.total_tokens == 8
    assert backend.info()["provider"] == "groq"
    assert backend.provider == "groq"
    assert backend.base_url == GROQ_BASE_URL


def test_capabilities_are_honest() -> None:
    caps = _backend(_chat_handler({}, served_model=GROQ_MODEL)).capabilities()
    assert caps.text is True
    assert caps.tool_calling is True  # chat-completions wire carries tool definitions
    assert caps.structured_output is True
    assert caps.streaming is False  # contract surface only; not implemented
    assert caps.vision is False  # gateway Message carries text only


def test_legacy_generate_dict_shape() -> None:
    backend = _backend(_chat_handler({}, served_model=GROQ_MODEL))
    data = backend.generate("hi", max_new_tokens=8, temperature=0.1)
    assert data["completion"] == "answer"
    assert data["provider"] == "groq"
    assert data["model_id"] == GROQ_MODEL


def test_key_never_appears_in_backend_info() -> None:
    backend = _backend(_chat_handler({}, served_model=GROQ_MODEL))
    assert "gsk-test" not in json.dumps(backend.info())


# ----------------------------------------------------------------------
# Error taxonomy (free-plan discipline: 429 is surfaced, never stormed)
# ----------------------------------------------------------------------


def test_rate_limit_carries_retry_after() -> None:
    backend = _backend(_status_handler(429, headers={"retry-after": "23"}))
    with pytest.raises(RateLimitedError) as excinfo:
        backend.generate_request(GenerationRequest.from_prompt("hi"))
    assert excinfo.value.kind is ErrorKind.RATE_LIMITED
    assert excinfo.value.retry_after == 23.0


@pytest.mark.parametrize("status", [401, 403])
def test_auth_errors(status: int) -> None:
    backend = _backend(_status_handler(status))
    with pytest.raises(BackendAuthError) as excinfo:
        backend.generate_request(GenerationRequest.from_prompt("hi"))
    assert excinfo.value.kind is ErrorKind.AUTH


def test_provider_error() -> None:
    backend = _backend(_status_handler(500))
    with pytest.raises(ProviderError) as excinfo:
        backend.generate_request(GenerationRequest.from_prompt("hi"))
    assert excinfo.value.kind is ErrorKind.PROVIDER_ERROR


# ----------------------------------------------------------------------
# Registration + cross-provider fallback
# ----------------------------------------------------------------------


def test_register_groq_models() -> None:
    router = ModelRouter()
    names = register_groq_models(
        router, ["openai/gpt-oss-120b", "qwen/qwen3.8-27b"], api_key="gsk-test"
    )
    assert names == ["openai/gpt-oss-120b", "qwen/qwen3.8-27b"]
    assert set(router.names) == set(names)


def test_groq_429_falls_back_across_providers() -> None:
    """Groq rate-limited -> Gemini rate-limited -> OpenRouter serves.

    The three free providers compose in the router's existing fallback
    chain; each 429 surfaces through the taxonomy with its kind
    recorded, and no provider's failure is mislabelled as another's.
    """

    def gemini_429(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429, json={"error": {"message": "Quota exceeded", "status": "RESOURCE_EXHAUSTED"}}
        )

    router = ModelRouter()
    router.register(
        GROQ_MODEL,
        groq_backend(GROQ_MODEL, api_key="gsk-test", client=_client(_status_handler(429))),
        kind=BackendKind.EXTERNAL,
    )
    router.register(
        GEMINI_MODEL,
        GeminiBackend(GEMINI_MODEL, api_key="AIza-test", client=_client(gemini_429)),
        kind=BackendKind.EXTERNAL,
    )
    router.register(
        NEMOTRON,
        OpenRouterBackend(
            NEMOTRON,
            api_key="k",
            client=_client(_chat_handler({}, served_model=NEMOTRON, text="from openrouter")),
        ),
        kind=BackendKind.EXTERNAL,
    )
    router.set_policy(RoutingPolicy(default=GROQ_MODEL, fallbacks=(GEMINI_MODEL, NEMOTRON)))
    result = router.generate_request(GenerationRequest.from_prompt("hi"))
    assert result.completion == "from openrouter"
    assert result.provider == "openrouter"
    assert result.fallback_used is True
    assert result.failed_backends == (GROQ_MODEL, GEMINI_MODEL)
    assert result.failures[GROQ_MODEL].startswith("rate_limited")
    assert result.failures[GEMINI_MODEL].startswith("rate_limited")


# ----------------------------------------------------------------------
# Key-gated registration through build_router + the operative registry
# ----------------------------------------------------------------------


def _model_row(
    provider: str,
    model_id: str,
    *,
    status: str = "unavailable",
    enabled: int = 0,
    is_default: int = 0,
) -> dict[str, Any]:
    return {
        "id": f"{provider}:{model_id}",
        "provider": provider,
        "model_id": model_id,
        "display_name": model_id,
        "capabilities_json": '{"text": true}',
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


def _app(store: TaskStore, external: Any = None) -> FastAPI:
    app = FastAPI()
    app.state.engine = None
    app.state.external_backend = external
    app.state.task_store = store
    return app


def test_groq_key_absent_registers_nothing() -> None:
    store = _store_with([_model_row("groq", "openai/gpt-oss-120b")])
    # A Gemini key alone must not activate Groq either.
    cfg = Settings(_env_file=None, gemini_api_key="AIza-test")
    router = build_router(_app(store), cfg, store=store)
    assert "openai/gpt-oss-120b" not in router.names
    assert "qwen/qwen3.8-27b" not in router.names


def test_groq_key_present_registers_registry_and_free_plan_models() -> None:
    store = _store_with(
        [
            _model_row("groq", "openai/gpt-oss-120b"),  # seeded by 0009, unavailable
            _model_row("groq", "openai/gpt-oss-20b", status="disabled"),  # operator veto
        ]
    )
    cfg = Settings(_env_file=None, groq_api_key="gsk-test")
    router = build_router(_app(store), cfg, store=store)
    # The seeded row becomes servable once the adapter exists (key present)…
    assert "openai/gpt-oss-120b" in router.names
    # …the verified free-plan set is registered even without catalogue rows…
    assert "qwen/qwen3.8-27b" in router.names
    # …but an explicitly disabled row vetoes even a built-in model.
    assert "openai/gpt-oss-20b" not in router.names

    described = {entry["name"]: entry for entry in router.describe()}
    assert described["openai/gpt-oss-120b"]["provider"] == "groq"
    assert described["openai/gpt-oss-120b"]["kind"] == "external"


# ----------------------------------------------------------------------
# New OpenRouter free slugs: registration + selectability
# ----------------------------------------------------------------------


def _openrouter_settings() -> Settings:
    return Settings(
        _env_file=None,
        external_llm_base_url=OPENROUTER_BASE_URL,
        external_llm_model=NEMOTRON,
        external_llm_api_key="or-test",
    )


def test_new_free_slugs_register_through_build_router() -> None:
    rows = [_model_row("openrouter", NEMOTRON, status="active", enabled=1, is_default=1)]
    rows += [_model_row("openrouter", slug, status="active", enabled=1) for slug in NEW_FREE_SLUGS]
    store = _store_with(rows)
    external = OpenRouterBackend(NEMOTRON, api_key="or-test")
    router = build_router(_app(store, external), _openrouter_settings(), store=store)
    for slug in NEW_FREE_SLUGS:
        assert slug in router.names
    # The Nemotron model stays the registry default — new rows are
    # selectable alternatives, not a default change.
    default = model_registry.resolve_default(store)
    assert default is not None and default.model_id == NEMOTRON


def test_new_free_slug_is_selectable_and_stamped() -> None:
    slug = "meta/muse-ember-1.1:free"
    captured: dict[str, Any] = {}
    router = ModelRouter()
    register_openrouter_models(
        router,
        [slug],
        api_key="or-test",
        client_factory=lambda s: _client(_chat_handler(captured, served_model=s)),
    )
    result = router.generate_request(GenerationRequest.from_prompt("hi"), model=slug)
    assert captured["json"]["model"] == slug  # slug passes through verbatim
    assert result.provider == "openrouter"
    assert result.model_id == slug
    assert result.completion == "answer"


# ----------------------------------------------------------------------
# Migration 0009
# ----------------------------------------------------------------------


def _alembic_config(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    monkeypatch.setenv("ALEMBIC_DATABASE_URL", f"sqlite:///{db_path}")
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    return cfg


def test_migration_0009_catalogue_facts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "scratch.db"
    cfg = _alembic_config(db, monkeypatch)
    command.upgrade(cfg, "head")
    conn = sqlite3.connect(db)
    try:
        groq_rows = {
            model_id: (status, enabled, context, pricing)
            for model_id, status, enabled, context, pricing in conn.execute(
                "SELECT model_id, status, enabled, context_window, pricing_json"
                " FROM models WHERE provider = 'groq'"
            )
        }
        or_rows = {
            model_id: (status, enabled, is_default, context, pricing)
            for model_id, status, enabled, is_default, context, pricing in conn.execute(
                "SELECT model_id, status, enabled, is_default, context_window, pricing_json"
                " FROM models WHERE provider = 'openrouter'"
            )
        }
    finally:
        conn.close()

    # Groq: verified free-plan facts recorded; availability stays a
    # runtime resolution, so rows remain unavailable + disabled.
    assert set(groq_rows) == {
        "openai/gpt-oss-120b",
        "openai/gpt-oss-20b",
        "qwen/qwen3.8-27b",
    }
    for _model_id, (status, enabled, context, pricing) in groq_rows.items():
        assert status == "unavailable" and enabled == 0
        assert context == 131_072
        parsed = json.loads(pricing)
        assert parsed["input_per_1m_usd"] == 0.0
        assert parsed["limits"] == {
            "requests_per_minute": 30,
            "requests_per_day": 1000,
            "tokens_per_day": 200000,
        }
    # The removed-from-free Llama models are NOT registered.
    assert "llama-3.3-70b-versatile" not in groq_rows
    assert "llama-3.1-8b-instant" not in groq_rows

    # OpenRouter: the five new slugs are operative (active + enabled),
    # none steals the default from the Nemotron model.
    for slug in NEW_FREE_SLUGS:
        status, enabled, is_default, _context, pricing = or_rows[slug]
        assert status == "active" and enabled == 1 and is_default == 0
        assert json.loads(pricing)["input_per_1m_usd"] == 0.0
    assert or_rows["meta/muse-ember-1.1:free"][3] == 1_048_576
    assert or_rows["google/gemma-4-31b-it:free"][3] == 262_144
    nemotron = or_rows[NEMOTRON]
    assert nemotron[2] == 1  # is_default unchanged

    command.downgrade(cfg, "0008")
    conn = sqlite3.connect(db)
    try:
        remaining_groq = conn.execute(
            "SELECT COUNT(*) FROM models WHERE provider = 'groq'"
        ).fetchone()[0]
        remaining_or = [
            row[0]
            for row in conn.execute("SELECT model_id FROM models WHERE provider = 'openrouter'")
        ]
    finally:
        conn.close()
    assert remaining_groq == 0
    assert remaining_or == [NEMOTRON]
