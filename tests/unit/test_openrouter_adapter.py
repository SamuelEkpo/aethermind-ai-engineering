"""OpenRouter adapter tests (MMIS-003, adapter #1 of the hybrid path).

No network and no live key: every call runs on httpx MockTransport.
Covers slug pass-through, provider/model traceability stamping, and
multi-model registration through the one adapter.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
from packages.model_router import (
    OPENROUTER_BASE_URL,
    BackendKind,
    GenerationRequest,
    ModelRouter,
    OpenRouterBackend,
    openrouter_backend,
    register_openrouter_models,
)

FREE_SLUG = "nvidia/nemotron-3-ultra-550b-a55b:free"
PAID_SLUG = "anthropic/claude-sonnet-4.5"


def _client(handler: Any) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _handler(captured: dict[str, Any], *, served_model: str) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["json"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "model": served_model,
                "choices": [{"message": {"content": "answer"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
            },
        )

    return handler


def test_slug_passes_through_verbatim_and_result_is_stamped() -> None:
    captured: dict[str, Any] = {}
    backend = openrouter_backend(
        PAID_SLUG, api_key="sk-test", client=_client(_handler(captured, served_model=PAID_SLUG))
    )
    result = backend.generate_request(GenerationRequest.from_prompt("plan this"))
    # The slug reaches the endpoint byte-for-byte; the aggregator routes on it.
    assert captured["json"]["model"] == PAID_SLUG
    assert captured["url"] == f"{OPENROUTER_BASE_URL}/chat/completions"
    assert captured["auth"] == "Bearer sk-test"
    # Traceability: provider + serving model recorded on the structured result.
    assert result.provider == "openrouter"
    assert result.model_id == PAID_SLUG
    assert result.usage.total_tokens == 8
    assert backend.info()["provider"] == "openrouter"


def test_backend_defaults_to_openrouter_base_url() -> None:
    backend = OpenRouterBackend(FREE_SLUG, client=_client(_handler({}, served_model=FREE_SLUG)))
    assert backend.base_url == OPENROUTER_BASE_URL
    assert backend.provider == "openrouter"
    assert backend.model == FREE_SLUG


def test_multiple_models_registered_and_selectable() -> None:
    captured: dict[str, dict[str, Any]] = {FREE_SLUG: {}, PAID_SLUG: {}}

    def factory(slug: str) -> httpx.Client:
        return _client(_handler(captured[slug], served_model=slug))

    router = ModelRouter()
    names = register_openrouter_models(
        router, [FREE_SLUG, PAID_SLUG], api_key="sk-test", client_factory=factory
    )
    assert names == [FREE_SLUG, PAID_SLUG]
    assert set(router.names) == {FREE_SLUG, PAID_SLUG}

    for slug in (FREE_SLUG, PAID_SLUG):
        result = router.generate_request(GenerationRequest.from_prompt("hi"), model=slug)
        assert result.backend == slug
        assert result.backend_kind == BackendKind.EXTERNAL.value
        assert result.provider == "openrouter"
        assert result.model_id == slug
        assert captured[slug]["json"]["model"] == slug


def test_free_slug_works_with_no_key_configured() -> None:
    captured: dict[str, Any] = {}
    backend = openrouter_backend(
        FREE_SLUG, client=_client(_handler(captured, served_model=FREE_SLUG))
    )
    result = backend.generate_request(GenerationRequest.from_prompt("hi"))
    assert captured["auth"] is None  # no key -> no Authorization header, still callable
    assert result.completion == "answer"
