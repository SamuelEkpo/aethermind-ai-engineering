"""Gateway contract v2 tests (MMIS-001): structured results, error taxonomy,
tool-call translation, cancellation, streaming contract. No network — every
HTTP call runs on httpx MockTransport, every other backend is a fake."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from packages.model_router import (
    BackendAuthError,
    BackendCancelledError,
    BackendCapabilities,
    BackendError,
    BackendKind,
    BackendTimeoutError,
    CancelToken,
    ErrorKind,
    GenerationChunk,
    GenerationRequest,
    GenerationResult,
    MalformedResponseError,
    Message,
    ModelRouter,
    NoBackendAvailableError,
    OpenAICompatibleBackend,
    ProviderError,
    RateLimitedError,
    RoutingPolicy,
    StreamingUnsupportedError,
    ToolDefinition,
    error_for_http_status,
)


def _client(handler: Any) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _ok_handler(content: str = "done", *, model: str = "served-model") -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": model,
                "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
            },
        )

    return handler


# ----------------------------------------------------------------------
# Structured results (traceability)
# ----------------------------------------------------------------------


def test_structured_result_carries_provider_model_and_usage() -> None:
    backend = OpenAICompatibleBackend(
        "http://llm.local/v1", "configured-slug", client=_client(_ok_handler()), provider="openai"
    )
    result = backend.generate_request(GenerationRequest.from_prompt("hello"))
    assert result.completion == "done"
    assert result.provider == "openai"
    # The model the endpoint reports as serving wins over the configured slug.
    assert result.model_id == "served-model"
    assert (result.usage.prompt_tokens, result.usage.completion_tokens) == (11, 7)
    assert result.usage.total_tokens == 18
    assert result.latency_ms is not None and result.latency_ms >= 0
    assert result.finish_reason == "stop"


def test_legacy_dict_is_enriched_with_traceability_fields() -> None:
    router = ModelRouter()
    router.register(
        "external",
        OpenAICompatibleBackend(
            "http://llm.local/v1", "slug", client=_client(_ok_handler()), provider="openrouter"
        ),
        kind=BackendKind.EXTERNAL,
    )
    out = router.generate("hello", model="external")
    # v1 keys unchanged
    assert out["completion"] == "done"
    assert out["model"] == "external"
    assert out["total_tokens"] == 18
    # v2 keys added
    assert out["provider"] == "openrouter"
    assert out["model_id"] == "served-model"
    assert out["usage"] == {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}
    assert out["latency_ms"] is not None


def test_router_generate_request_stamps_provenance_and_fallback_kinds() -> None:
    failing = OpenAICompatibleBackend(
        "http://x", "m", client=_client(lambda r: httpx.Response(429, json={}))
    )
    router = ModelRouter(RoutingPolicy(default="a", fallbacks=("b",)))
    router.register("a", failing)
    router.register(
        "b",
        OpenAICompatibleBackend("http://y", "m2", client=_client(_ok_handler("rescued"))),
        kind=BackendKind.EXTERNAL,
    )
    result = router.generate_request(GenerationRequest.from_prompt("hi"))
    assert result.completion == "rescued"
    assert result.backend == "b"
    assert result.backend_kind == "external"
    assert result.fallback_used is True
    assert result.failed_backends == ("a",)
    assert result.failures["a"].startswith("rate_limited")


def test_router_adapts_v1_only_backends() -> None:
    class V1Only:
        def generate(self, prompt: str, **_: Any) -> dict[str, Any]:
            return {
                "prompt": prompt,
                "text": prompt + " v1",
                "completion": " v1",
                "prompt_tokens": 2,
                "completion_tokens": 1,
                "total_tokens": 3,
            }

        def info(self) -> dict[str, Any]:
            return {}

    router = ModelRouter()
    router.register("legacy", V1Only())  # type: ignore[arg-type]
    result = router.generate_request(GenerationRequest.from_prompt("hey"))
    assert isinstance(result, GenerationResult)
    assert result.completion == " v1"
    assert result.usage.total_tokens == 3
    assert result.latency_ms is not None


# ----------------------------------------------------------------------
# Error taxonomy
# ----------------------------------------------------------------------


def test_error_for_http_status_mapping() -> None:
    assert error_for_http_status(429, "x").kind is ErrorKind.RATE_LIMITED
    assert error_for_http_status(401, "x").kind is ErrorKind.AUTH
    assert error_for_http_status(403, "x").kind is ErrorKind.AUTH
    assert error_for_http_status(408, "x").kind is ErrorKind.TIMEOUT
    assert error_for_http_status(500, "x").kind is ErrorKind.PROVIDER_ERROR
    assert error_for_http_status(400, "x").kind is ErrorKind.PROVIDER_ERROR
    assert isinstance(error_for_http_status(429, "x"), RateLimitedError)
    assert isinstance(error_for_http_status(401, "x"), BackendAuthError)
    assert isinstance(error_for_http_status(500, "x"), ProviderError)


def _backend_raising(exc: Exception) -> OpenAICompatibleBackend:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    return OpenAICompatibleBackend("http://x", "m", client=_client(handler))


def test_timeout_maps_to_timeout_kind() -> None:
    backend = _backend_raising(httpx.ReadTimeout("slow"))
    with pytest.raises(BackendTimeoutError) as info:
        backend.generate_request(GenerationRequest.from_prompt("hi"))
    assert info.value.kind is ErrorKind.TIMEOUT
    assert isinstance(info.value, BackendError)


def test_rate_limit_maps_with_retry_after() -> None:
    backend = OpenAICompatibleBackend(
        "http://x",
        "m",
        client=_client(lambda r: httpx.Response(429, json={}, headers={"retry-after": "2.5"})),
    )
    with pytest.raises(RateLimitedError) as info:
        backend.generate_request(GenerationRequest.from_prompt("hi"))
    assert info.value.kind is ErrorKind.RATE_LIMITED
    assert info.value.status_code == 429
    assert info.value.retry_after == 2.5


def test_auth_and_provider_error_kinds() -> None:
    for status, kind in (
        (401, ErrorKind.AUTH),
        (403, ErrorKind.AUTH),
        (500, ErrorKind.PROVIDER_ERROR),
    ):
        backend = OpenAICompatibleBackend(
            "http://x", "m", client=_client(lambda r, s=status: httpx.Response(s, json={}))
        )
        with pytest.raises(BackendError) as info:
            backend.generate_request(GenerationRequest.from_prompt("hi"))
        assert info.value.kind is kind
        assert info.value.status_code == status


def test_malformed_response_kind() -> None:
    backend = OpenAICompatibleBackend(
        "http://x", "m", client=_client(lambda r: httpx.Response(200, json={"oops": 1}))
    )
    with pytest.raises(MalformedResponseError) as info:
        backend.generate_request(GenerationRequest.from_prompt("hi"))
    assert info.value.kind is ErrorKind.MALFORMED


def test_connect_failure_maps_to_unavailable() -> None:
    backend = _backend_raising(httpx.ConnectError("refused"))
    with pytest.raises(BackendError) as info:
        backend.generate_request(GenerationRequest.from_prompt("hi"))
    assert info.value.kind is ErrorKind.UNAVAILABLE


# ----------------------------------------------------------------------
# Messages, tools, structured output (translation surface)
# ----------------------------------------------------------------------


def test_messages_are_sent_verbatim() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["json"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}], "usage": {}})

    backend = OpenAICompatibleBackend("http://x", "m", client=_client(handler))
    request = GenerationRequest(
        messages=(Message("system", "be terse"), Message("user", "hi")),
        max_new_tokens=5,
    )
    backend.generate_request(request)
    assert seen["json"]["messages"] == [
        {"role": "system", "content": "be terse"},
        {"role": "user", "content": "hi"},
    ]
    assert seen["json"]["max_tokens"] == 5


def test_tool_definitions_pass_through_and_calls_parse_back() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["json"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "read_file",
                                        "arguments": '{"path": "a.py"}',
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            },
        )

    backend = OpenAICompatibleBackend("http://x", "m", client=_client(handler))
    tool = ToolDefinition(
        name="read_file", description="Read a file", parameters={"type": "object"}
    )
    result = backend.generate_request(GenerationRequest.from_prompt("read a.py", tools=(tool,)))
    sent_tools = seen["json"]["tools"]
    assert sent_tools[0]["type"] == "function"
    assert sent_tools[0]["function"]["name"] == "read_file"
    assert sent_tools[0]["function"]["parameters"] == {"type": "object"}
    (call,) = result.tool_calls
    assert call.id == "call_1"
    assert call.name == "read_file"
    assert call.arguments == {"path": "a.py"}
    assert call.raw_arguments == '{"path": "a.py"}'
    assert result.finish_reason == "tool_calls"


def test_capabilities_advertised_honestly() -> None:
    caps = OpenAICompatibleBackend("http://x", "m", client=_client(_ok_handler())).capabilities()
    assert caps.tool_calling is True
    assert caps.structured_output is True
    # Streaming is in the contract but not implemented by this adapter.
    assert caps.streaming is False
    assert caps.to_dict() == {
        "text": True,
        "vision": False,
        "toolCalling": True,
        "structuredOutput": True,
        "streaming": False,
    }


# ----------------------------------------------------------------------
# Cancellation + streaming contract
# ----------------------------------------------------------------------


def test_precancelled_token_aborts_before_any_backend_call() -> None:
    token = CancelToken()
    token.cancel()
    router = ModelRouter()
    router.register(
        "external",
        OpenAICompatibleBackend("http://x", "m", client=_client(_ok_handler())),
        kind=BackendKind.EXTERNAL,
    )
    with pytest.raises(BackendCancelledError) as info:
        router.generate_request(GenerationRequest.from_prompt("hi", cancel=token))
    assert info.value.kind is ErrorKind.CANCELLED


def test_cancelled_error_is_not_a_fallback_trigger() -> None:
    # Even with a healthy fallback registered, cancellation must abort.
    token = CancelToken()
    token.cancel()
    router = ModelRouter(RoutingPolicy(default="a", fallbacks=("b",)))
    router.register("a", OpenAICompatibleBackend("http://x", "m", client=_client(_ok_handler())))
    router.register("b", OpenAICompatibleBackend("http://y", "m", client=_client(_ok_handler())))
    with pytest.raises(BackendCancelledError):
        router.generate_request(GenerationRequest.from_prompt("hi", cancel=token), task=None)


def test_streaming_unsupported_raises_contract_error() -> None:
    router = ModelRouter()
    router.register(
        "external",
        OpenAICompatibleBackend("http://x", "m", client=_client(_ok_handler())),
        kind=BackendKind.EXTERNAL,
    )
    with pytest.raises(StreamingUnsupportedError):
        list(router.generate_stream(GenerationRequest.from_prompt("hi")))


def test_streaming_backend_streams_through_router() -> None:
    class Streamer:
        def generate(self, prompt: str, **_: Any) -> dict[str, Any]:
            raise AssertionError("streaming path must not use generate")

        def info(self) -> dict[str, Any]:
            return {}

        def capabilities(self) -> BackendCapabilities:
            return BackendCapabilities(streaming=True)

        def generate_stream(self, request: GenerationRequest) -> Iterator[GenerationChunk]:
            yield GenerationChunk(text="a")
            yield GenerationChunk(text="b", finish_reason="stop")

    router = ModelRouter()
    router.register("s", Streamer())  # type: ignore[arg-type]
    chunks = list(router.generate_stream(GenerationRequest.from_prompt("hi")))
    assert [c.text for c in chunks] == ["a", "b"]
    assert chunks[-1].finish_reason == "stop"


def test_all_candidates_failing_keeps_failure_kinds() -> None:
    router = ModelRouter(RoutingPolicy(default="a"))
    router.register(
        "a",
        OpenAICompatibleBackend(
            "http://x", "m", client=_client(lambda r: httpx.Response(503, json={}))
        ),
    )
    with pytest.raises(NoBackendAvailableError) as info:
        router.generate_request(GenerationRequest.from_prompt("hi"))
    assert "provider_error" not in info.value.failures["a"]  # failures stay human strings
    assert "HTTP 503" in info.value.failures["a"]
