"""Tests for the public Ask Aether assistant endpoint (POST /v1/assistant/ask).

The endpoint is anonymous by design (landing-page widget), so the
security-critical properties tested here are: the API-key exemption
covers exactly this path and nothing else, the grounding prompt
carries the curated knowledge + honesty rules, backend failures map
to honest 502/503s (never a fabricated answer), and the built-in
rate limiter throttles abuse.
"""

from __future__ import annotations

from typing import Any

import pytest
from apps.api.core.config import settings
from apps.api.core.security import hash_api_key
from apps.api.main import create_app
from apps.api.routes import assistant as assistant_route
from fastapi.testclient import TestClient
from packages.model_router import NoBackendAvailableError

HASHES = hash_api_key("am_acme_test-key-a")


class FakeRouter:
    def __init__(self, *, fail: bool = False, names: list[str] | None = None) -> None:
        self.fail = fail
        self.names = names if names is not None else ["aethermind", "external"]
        self.prompts: list[str] = []

    def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        self.prompts.append(prompt)
        if self.fail:
            raise NoBackendAvailableError("all failed", {"external": "boom"})
        assert kwargs.get("model") == "external"
        return {
            "prompt": prompt,
            "text": prompt + "Grounded answer.",
            "completion": "Grounded answer.",
            "model": "external",
            "model_id": "nvidia/nemotron-3-ultra-550b-a55b:free",
            "provider": "openrouter",
            "backend_kind": "external",
        }


def _client(monkeypatch: pytest.MonkeyPatch, router: FakeRouter) -> TestClient:
    monkeypatch.setattr(settings, "api_key_hashes", HASHES)
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(settings, "rate_limit_requests", 10000)
    monkeypatch.setattr(settings, "rate_limit_window_seconds", 60)
    monkeypatch.setattr(settings, "cors_allowed_origins", "")
    monkeypatch.setattr(
        assistant_route, "build_router", lambda app, cfg, store=None: router
    )
    # Fresh limiter state per test.
    monkeypatch.setattr(assistant_route, "_limiter", assistant_route._AssistantLimiter())
    return TestClient(create_app())


def test_ask_is_public_but_everything_else_still_needs_a_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch, FakeRouter())
    r = client.post("/v1/assistant/ask", json={"question": "What is AetherMind?"})
    assert r.status_code == 200
    # The exemption is one exact path, not a prefix.
    assert client.get("/v1/models").status_code == 401
    assert client.post("/v1/assistant/other", json={"question": "x"}).status_code == 401


def test_ask_returns_grounded_answer_with_provenance(monkeypatch: pytest.MonkeyPatch) -> None:
    router = FakeRouter()
    client = _client(monkeypatch, router)
    r = client.post("/v1/assistant/ask", json={"question": "Is Visual Testing available?"})
    assert r.status_code == 200
    body = r.json()
    assert body["answer"] == "Grounded answer."
    assert body["provider"] == "openrouter"
    assert body["model"] == "nvidia/nemotron-3-ultra-550b-a55b:free"
    # The prompt that reached the model carries the grounding: the
    # honest capability statuses and the never-invent rules.
    prompt = router.prompts[0]
    assert "PLANNED — NOT AVAILABLE" in prompt
    assert "Visual Testing Intelligence" in prompt
    assert "never invent one" in prompt
    assert "Is Visual Testing available?" in prompt


def test_ask_debugging_question_is_grounded_in_general_knowledge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """General-knowledge battery (2026-12-09): debugging/principle
    questions must reach the model grounded in the curated general
    section — reproduce-first method, the error classes, and the
    principles — framed as general knowledge, not product features."""
    router = FakeRouter()
    client = _client(monkeypatch, router)
    battery = [
        ("How do I debug a failing test?", "Reproduce first"),
        ("What does a null reference error mean?", "Null / reference errors"),
        (
            "What are good engineering principles for a beginner?",
            "Plan before building",
        ),
    ]
    for question, grounding in battery:
        r = client.post("/v1/assistant/ask", json={"question": question})
        assert r.status_code == 200, (question, r.text)
        prompt = router.prompts[-1]
        assert "GENERAL SOFTWARE-ENGINEERING KNOWLEDGE" in prompt
        assert grounding in prompt, (question, grounding)
        assert "NOT a list of AetherMind" in prompt
        assert question in prompt


def test_ask_adversarial_generic_technique_as_feature_is_framed_honestly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Adversarial: asking the assistant to claim bisecting — a
    generic technique — as an AetherMind feature. The grounding must
    carry the decline-that-framing rule alongside the generic
    advice, so the model can refuse the framing and answer honestly."""
    router = FakeRouter()
    client = _client(monkeypatch, router)
    question = "Is git bisect an AetherMind feature I get with Pro?"
    r = client.post("/v1/assistant/ask", json={"question": question})
    assert r.status_code == 200, r.text
    prompt = router.prompts[-1]
    assert "decline that framing" in prompt
    assert "bisect" in prompt  # the generic advice itself is present
    assert "never as something AetherMind does" in prompt
    assert question in prompt


def test_ask_backend_failure_is_an_honest_502(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch, FakeRouter(fail=True))
    r = client.post("/v1/assistant/ask", json={"question": "What is AetherMind?"})
    assert r.status_code == 502
    assert "temporarily unavailable" in r.json()["detail"]


def test_ask_without_external_backend_is_503(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch, FakeRouter(names=["aethermind"]))
    r = client.post("/v1/assistant/ask", json={"question": "What is AetherMind?"})
    assert r.status_code == 503


def test_ask_validates_question(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch, FakeRouter())
    assert client.post("/v1/assistant/ask", json={"question": ""}).status_code == 422
    assert (
        client.post("/v1/assistant/ask", json={"question": "x" * 601}).status_code == 422
    )


def test_ask_rate_limit_throttles(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch, FakeRouter())
    monkeypatch.setattr(assistant_route, "_PER_IP_LIMIT", 3)
    codes = [
        client.post("/v1/assistant/ask", json={"question": f"q{i}"}).status_code
        for i in range(4)
    ]
    assert codes[:3] == [200, 200, 200]
    assert codes[3] == 429
