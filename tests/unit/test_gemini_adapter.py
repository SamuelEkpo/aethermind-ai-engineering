"""Gemini direct adapter tests (MMIS-003, MT6 — Gemini half).

No network and no live key: every call runs on httpx MockTransport.
Covers the native generateContent request/response translation, the
tool-call pass-through, the normalized error taxonomy (incl. the
free-tier 429 carrying Retry-After), key-gated router registration
through the operative registry, fallback to the OpenRouter path, and
migration 0008's verified catalogue facts.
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
    GEMINI_BASE_URL,
    BackendAuthError,
    BackendKind,
    BackendTimeoutError,
    BackendUnavailableError,
    ErrorKind,
    GeminiBackend,
    GenerationRequest,
    MalformedResponseError,
    Message,
    ModelRouter,
    OpenRouterBackend,
    ProviderError,
    RateLimitedError,
    RoutingPolicy,
    ToolDefinition,
    gemini_backend,
    register_gemini_models,
)

NOW = "2026-12-09T00:00:00+00:00"
ROOT = Path(__file__).resolve().parents[2]
MODEL = "gemini-3.8-flash"


def _client(handler: Any) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _ok_handler(captured: dict[str, Any], *, text: str = "answer") -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["key"] = request.headers.get("x-goog-api-key")
        captured["json"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "modelVersion": MODEL,
                "candidates": [
                    {
                        "content": {"role": "model", "parts": [{"text": text}]},
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 11,
                    "candidatesTokenCount": 7,
                    "totalTokenCount": 18,
                },
            },
        )

    return handler


def _backend(handler: Any, model: str = MODEL) -> GeminiBackend:
    return gemini_backend(model, api_key="AIza-test", client=_client(handler))


# ----------------------------------------------------------------------
# Request shaping + response mapping
# ----------------------------------------------------------------------


def test_request_shape_and_response_mapping() -> None:
    captured: dict[str, Any] = {}
    backend = _backend(_ok_handler(captured))
    result = backend.generate_request(
        GenerationRequest(
            messages=(
                Message(role="system", content="be precise"),
                Message(role="user", content="plan this"),
                Message(role="assistant", content="draft"),
                Message(role="user", content="revise it"),
            ),
            max_new_tokens=256,
            temperature=0.2,
            top_k=16,
        )
    )
    assert captured["url"] == f"{GEMINI_BASE_URL}/models/{MODEL}:generateContent"
    assert captured["key"] == "AIza-test"  # header, never the URL
    payload = captured["json"]
    assert payload["systemInstruction"] == {"parts": [{"text": "be precise"}]}
    assert payload["contents"] == [
        {"role": "user", "parts": [{"text": "plan this"}]},
        {"role": "model", "parts": [{"text": "draft"}]},
        {"role": "user", "parts": [{"text": "revise it"}]},
    ]
    assert payload["generationConfig"] == {
        "maxOutputTokens": 256,
        "temperature": 0.2,
        "topK": 16,
    }
    # Traceability: provider + the modelVersion Google reports as serving.
    assert result.provider == "google"
    assert result.model_id == MODEL
    assert result.completion == "answer"
    assert result.finish_reason == "STOP"
    assert result.usage.prompt_tokens == 11
    assert result.usage.completion_tokens == 7
    assert result.usage.total_tokens == 18
    assert backend.info()["provider"] == "google"
    assert backend.info()["kind"] == "gemini"


def test_capabilities_are_honest() -> None:
    caps = _backend(_ok_handler({})).capabilities()
    assert caps.text is True
    assert caps.tool_calling is True  # native function calling, translated below
    assert caps.structured_output is True
    assert caps.streaming is False  # contract surface only; not implemented
    assert caps.vision is False  # gateway Message carries text only


def test_tool_call_round_trip() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["json"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "modelVersion": MODEL,
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [
                                {
                                    "functionCall": {
                                        "name": "run_tests",
                                        "args": {"path": "tests/"},
                                    }
                                }
                            ],
                        },
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 2},
            },
        )

    backend = _backend(handler)
    result = backend.generate_request(
        GenerationRequest.from_prompt(
            "check it",
            tools=(
                ToolDefinition(
                    name="run_tests",
                    description="Run the test suite",
                    parameters={"type": "object", "properties": {"path": {"type": "string"}}},
                ),
            ),
        )
    )
    declarations = captured["json"]["tools"][0]["functionDeclarations"]
    assert declarations == [
        {
            "name": "run_tests",
            "description": "Run the test suite",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
        }
    ]
    assert len(result.tool_calls) == 1
    call = result.tool_calls[0]
    assert call.name == "run_tests"
    assert call.arguments == {"path": "tests/"}
    assert call.id is None  # Gemini function calls carry no id
    # usageMetadata omitted totalTokenCount here; the adapter derives
    # the total from prompt + candidates, as the OpenRouter one does.
    assert result.usage.total_tokens == 5


def test_response_format_maps_to_generation_config() -> None:
    captured: dict[str, Any] = {}
    backend = _backend(_ok_handler(captured))
    backend.generate_request(
        GenerationRequest.from_prompt(
            "json please",
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}}
                },
            },
        )
    )
    config = captured["json"]["generationConfig"]
    assert config["responseMimeType"] == "application/json"
    assert config["responseSchema"] == {"type": "object", "properties": {"ok": {"type": "boolean"}}}


def test_legacy_generate_dict_shape() -> None:
    backend = _backend(_ok_handler({}))
    data = backend.generate("hi", max_new_tokens=8, temperature=0.1)
    assert data["completion"] == "answer"
    assert data["provider"] == "google"
    assert data["model_id"] == MODEL
    assert data["total_tokens"] == 18


# ----------------------------------------------------------------------
# Error taxonomy (free-tier discipline: 429 is surfaced, never stormed)
# ----------------------------------------------------------------------


def _error_handler(status: int, body: dict[str, Any], headers: dict[str, str] | None = None) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=body, headers=headers or {})

    return handler


def test_rate_limit_carries_retry_after() -> None:
    backend = _backend(
        _error_handler(
            429,
            {"error": {"code": 429, "message": "Quota exceeded", "status": "RESOURCE_EXHAUSTED"}},
            headers={"retry-after": "17"},
        )
    )
    with pytest.raises(RateLimitedError) as excinfo:
        backend.generate_request(GenerationRequest.from_prompt("hi"))
    assert excinfo.value.kind is ErrorKind.RATE_LIMITED
    assert excinfo.value.retry_after == 17.0
    assert "Quota exceeded" in str(excinfo.value)


@pytest.mark.parametrize("status", [401, 403])
def test_auth_errors(status: int) -> None:
    backend = _backend(_error_handler(status, {"error": {"message": "bad key"}}))
    with pytest.raises(BackendAuthError) as excinfo:
        backend.generate_request(GenerationRequest.from_prompt("hi"))
    assert excinfo.value.kind is ErrorKind.AUTH


def test_provider_error() -> None:
    backend = _backend(_error_handler(500, {"error": {"message": "internal"}}))
    with pytest.raises(ProviderError) as excinfo:
        backend.generate_request(GenerationRequest.from_prompt("hi"))
    assert excinfo.value.kind is ErrorKind.PROVIDER_ERROR


def test_timeout_and_unavailable() -> None:
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    def connect_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(BackendTimeoutError):
        _backend(timeout_handler).generate_request(GenerationRequest.from_prompt("hi"))
    with pytest.raises(BackendUnavailableError):
        _backend(connect_handler).generate_request(GenerationRequest.from_prompt("hi"))


def test_malformed_and_blocked_responses() -> None:
    with pytest.raises(MalformedResponseError):
        _backend(_ok_handler_empty()).generate_request(GenerationRequest.from_prompt("hi"))

    def blocked(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"promptFeedback": {"blockReason": "SAFETY"}})

    with pytest.raises(ProviderError, match="SAFETY"):
        _backend(blocked).generate_request(GenerationRequest.from_prompt("hi"))


def _ok_handler_empty() -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={})

    return handler


# ----------------------------------------------------------------------
# Registration + fallback to the OpenRouter path
# ----------------------------------------------------------------------


def test_register_gemini_models() -> None:
    router = ModelRouter()
    names = register_gemini_models(
        router, ["gemini-3.8-flash", "gemini-3.5-flash-lite"], api_key="AIza-test"
    )
    assert names == ["gemini-3.8-flash", "gemini-3.5-flash-lite"]
    assert set(router.names) == set(names)


def test_gemini_failure_falls_back_to_openrouter() -> None:
    def gemini_429(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429, json={"error": {"message": "Quota exceeded", "status": "RESOURCE_EXHAUSTED"}}
        )

    def openrouter_ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "slug-a",
                "choices": [{"message": {"content": "from openrouter"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    router = ModelRouter()
    router.register(
        MODEL,
        gemini_backend(MODEL, api_key="AIza-test", client=_client(gemini_429)),
        kind=BackendKind.EXTERNAL,
    )
    router.register(
        "slug-a",
        OpenRouterBackend("slug-a", api_key="k", client=_client(openrouter_ok)),
        kind=BackendKind.EXTERNAL,
    )
    router.set_policy(RoutingPolicy(default=MODEL, fallbacks=("slug-a",)))
    result = router.generate_request(GenerationRequest.from_prompt("hi"))
    assert result.completion == "from openrouter"
    assert result.provider == "openrouter"
    assert result.fallback_used is True
    assert result.failed_backends == (MODEL,)
    assert result.failures[MODEL].startswith("rate_limited")


# ----------------------------------------------------------------------
# Key-gated registration through build_router + the operative registry
# ----------------------------------------------------------------------


def _model_row(
    provider: str,
    model_id: str,
    *,
    status: str = "unavailable",
    enabled: int = 0,
) -> dict[str, Any]:
    return {
        "id": f"{provider}:{model_id}",
        "provider": provider,
        "model_id": model_id,
        "display_name": model_id,
        "capabilities_json": '{"text": true}',
        "is_default": 0,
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


def _app(store: TaskStore) -> FastAPI:
    app = FastAPI()
    app.state.engine = None
    app.state.external_backend = None
    app.state.task_store = store
    return app


def test_key_absent_registers_nothing() -> None:
    store = _store_with([_model_row("google", "gemini-2.5-pro")])
    router = build_router(_app(store), Settings(_env_file=None), store=store)
    assert not any(name.startswith("gemini") for name in router.names)


def test_key_present_registers_registry_and_free_tier_models() -> None:
    store = _store_with(
        [
            _model_row("google", "gemini-2.5-pro"),  # seeded by 0007, unavailable + disabled-flag
            _model_row("google", "gemini-3.8-flash", status="disabled"),  # operator veto
        ]
    )
    cfg = Settings(_env_file=None, gemini_api_key="AIza-test")
    router = build_router(_app(store), cfg, store=store)
    # The seeded row becomes servable once the adapter exists (key present)…
    assert "gemini-2.5-pro" in router.names
    # …the verified free-tier set is registered even without catalogue rows…
    assert "gemini-3.5-flash-lite" in router.names
    # …but an explicitly disabled row vetoes even a built-in model.
    assert "gemini-3.8-flash" not in router.names

    described = {entry["name"]: entry for entry in router.describe()}
    assert described["gemini-2.5-pro"]["provider"] == "google"
    assert described["gemini-2.5-pro"]["kind"] == "external"


def test_registry_helpers_resolve_availability() -> None:
    store = _store_with(
        [
            _model_row("google", "gemini-2.5-pro"),
            _model_row("google", "gemini-x", status="disabled"),
            _model_row("openai", "gpt-4o"),
        ]
    )
    rows = store.list_models()
    assert model_registry.direct_adapter_models(rows, "google", adapter_available=False) == []
    servable = model_registry.direct_adapter_models(rows, "google", adapter_available=True)
    assert [row.model_id for row in servable] == ["gemini-2.5-pro"]
    assert model_registry.disabled_model_ids(rows, "google") == {"gemini-x"}


def test_key_never_appears_in_backend_info() -> None:
    backend = _backend(_ok_handler({}))
    assert "AIza-test" not in json.dumps(backend.info())


# ----------------------------------------------------------------------
# Migration 0008
# ----------------------------------------------------------------------


def _alembic_config(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    monkeypatch.setenv("ALEMBIC_DATABASE_URL", f"sqlite:///{db_path}")
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    return cfg


def test_migration_0008_catalogue_facts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "scratch.db"
    cfg = _alembic_config(db, monkeypatch)
    command.upgrade(cfg, "head")
    conn = sqlite3.connect(db)
    try:
        rows = {
            model_id: (status, enabled, context, pricing)
            for model_id, status, enabled, context, pricing in conn.execute(
                "SELECT model_id, status, enabled, context_window, pricing_json"
                " FROM models WHERE provider = 'google'"
            )
        }
    finally:
        conn.close()
    # Verified free-tier facts recorded; availability stays a runtime
    # resolution, so rows remain unavailable + disabled in the data.
    for model_id in ("gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-2.5-pro"):
        status, enabled, context, pricing = rows[model_id]
        assert status == "unavailable" and enabled == 0
        assert context == 1_048_576
        assert json.loads(pricing)["input_per_1m_usd"] == 0.0

    command.downgrade(cfg, "0007")
    conn = sqlite3.connect(db)
    try:
        remaining = [
            row[0] for row in conn.execute("SELECT model_id FROM models WHERE provider = 'google'")
        ]
        pro_context = conn.execute(
            "SELECT context_window FROM models WHERE model_id = 'gemini-2.5-pro'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert remaining == ["gemini-2.5-pro"]
    assert pro_context is None
