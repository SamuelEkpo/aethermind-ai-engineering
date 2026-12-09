"""Planning candidate chain (2026-12-09 diagnosis).

Live evidence: the registry-pinned free reasoning model took ~45s
for a 512-token completion against a 30s backend timeout, and the
router's explicit-pin semantics allow no fallback — so one slow
provider took ALL planning (core and specialist) down with
``planner_error`` while other registered models were healthy.

``_model_complete`` now walks a chain: pin first, then the fast
Gemini models, then every other registered external backend. These
tests pin the chain's semantics with a fake router — no network.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from apps.api.routes import tasks as tasks_routes
from packages.model_router import BackendTimeoutError, GenerationResult, NoBackendAvailableError


class _FakeRouter:
    def __init__(self, behaviour: dict[str, Any]) -> None:
        self._behaviour = behaviour
        self.names = list(behaviour)
        self.calls: list[str] = []

    def generate_request(self, request: Any, *, model: str) -> GenerationResult:
        self.calls.append(model)
        outcome = self._behaviour[model]
        if isinstance(outcome, Exception):
            raise outcome
        return GenerationResult(completion=outcome, provider="fake", model_id=model)


def _install(monkeypatch: pytest.MonkeyPatch, router: _FakeRouter, pin: str) -> None:
    monkeypatch.setattr(tasks_routes, "build_router", lambda *_a, **_k: router)
    monkeypatch.setattr(tasks_routes, "planning_pin", lambda *_a, **_k: pin)


def _app() -> Any:
    return SimpleNamespace(state=SimpleNamespace(task_store=None))


def test_pin_success_short_circuits(monkeypatch: pytest.MonkeyPatch) -> None:
    router = _FakeRouter({"pin-model": "{}", "gemini-3.5-flash-lite": "{}"})
    _install(monkeypatch, router, "pin-model")
    result = tasks_routes._model_complete(_app(), "prompt")
    assert result.completion == "{}"
    assert result.fallback_used is False
    assert router.calls == ["pin-model"]


def test_pin_timeout_falls_back_to_gemini(monkeypatch: pytest.MonkeyPatch) -> None:
    router = _FakeRouter(
        {
            "pin-model": BackendTimeoutError("timed out after 30s"),
            "gemini-3.5-flash-lite": '{"summary": "ok"}',
            "other-model": "{}",
        }
    )
    _install(monkeypatch, router, "pin-model")
    result = tasks_routes._model_complete(_app(), "prompt")
    assert result.completion == '{"summary": "ok"}'
    assert result.model_id == "gemini-3.5-flash-lite"
    assert result.fallback_used is True
    assert result.failed_backends == ("pin-model",)
    assert router.calls == ["pin-model", "gemini-3.5-flash-lite"]


def test_empty_completion_falls_through(monkeypatch: pytest.MonkeyPatch) -> None:
    router = _FakeRouter({"pin-model": "   ", "gemini-3.5-flash-lite": '{"summary": "real"}'})
    _install(monkeypatch, router, "pin-model")
    result = tasks_routes._model_complete(_app(), "prompt")
    assert result.completion == '{"summary": "real"}'
    assert result.fallback_used is True


def test_all_candidates_erroring_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    router = _FakeRouter(
        {
            "pin-model": BackendTimeoutError("slow"),
            "gemini-3.5-flash-lite": BackendTimeoutError("slow too"),
        }
    )
    _install(monkeypatch, router, "pin-model")
    with pytest.raises(NoBackendAvailableError):
        tasks_routes._model_complete(_app(), "prompt")


def test_local_backend_is_never_a_planning_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    router = _FakeRouter({"aethermind": "local text", "pin-model": BackendTimeoutError("slow")})
    _install(monkeypatch, router, "pin-model")
    with pytest.raises(NoBackendAvailableError):
        tasks_routes._model_complete(_app(), "prompt")
    assert "aethermind" not in router.calls
