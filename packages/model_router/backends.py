"""Concrete backends: an OpenAI-compatible HTTP integration for open-weight models.

Works with any server exposing ``POST {base_url}/chat/completions`` (vLLM,
llama.cpp server, Ollama's OpenAI endpoint, hosted providers, ...).

Both backends also implement the gateway contract v2 (see
``gateway.py``): ``generate_request`` returns a structured
:class:`GenerationResult` carrying the serving provider/model identity and
token usage, and failures are raised as the normalized error taxonomy
(``base.ErrorKind``) instead of flattened strings (MMIS-001).
"""

from __future__ import annotations

import json
import time
from typing import Any

import httpx

from .base import (
    BackendError,
    BackendTimeoutError,
    BackendUnavailableError,
    GenerationBackend,
    MalformedResponseError,
    ProviderError,
    error_for_http_status,
)
from .gateway import (
    BackendCapabilities,
    GenerationRequest,
    GenerationResult,
    TokenUsage,
    ToolCall,
)


class LocalBackend:
    """Adapts the project's own InferenceEngine (or any GenerationBackend).

    Converts unexpected runtime failures into BackendError so the router can
    fall back instead of surfacing a 500.
    """

    def __init__(self, engine: GenerationBackend) -> None:
        self._engine = engine

    def generate(
        self,
        prompt: str,
        *,
        max_new_tokens: int = 64,
        temperature: float = 0.8,
        top_k: int | None = 40,
    ) -> dict[str, Any]:
        try:
            return self._engine.generate(
                prompt,
                max_new_tokens=max_new_tokens,
                temperature=temperature,
                top_k=top_k,
            )
        except BackendError:
            raise
        except Exception as exc:
            raise ProviderError(f"local model failed: {exc}") from exc

    def generate_request(self, request: GenerationRequest) -> GenerationResult:
        """Gateway v2 path: flatten to the engine's prompt protocol, wrap the result."""
        if request.cancel is not None:
            request.cancel.raise_if_cancelled()
        data = self.generate(
            request.prompt_text(),
            max_new_tokens=request.max_new_tokens,
            temperature=request.temperature,
            top_k=request.top_k,
        )
        usage = data.get("usage")
        return GenerationResult(
            completion=str(data.get("completion", "")),
            prompt=str(data.get("prompt", request.prompt_text())),
            provider=data.get("provider") or "local",
            model_id=data.get("model_id"),
            usage=TokenUsage.from_dict(usage)
            if isinstance(usage, dict)
            else TokenUsage.from_dict(data),
            latency_ms=data.get("latency_ms"),
            finish_reason=data.get("finish_reason"),
        )

    def capabilities(self) -> BackendCapabilities:
        # The research engine is text-only: no vision, tools, structured
        # output or streaming pass through its prompt protocol.
        return BackendCapabilities()

    def info(self) -> dict[str, Any]:
        return self._engine.info()


class OpenAICompatibleBackend:
    """Calls an external chat-completions endpoint; never loads weights locally.

    ``provider`` names the serving provider for traceability (e.g.
    ``"openrouter"`` for the OpenRouter adapter); a bare compatible
    endpoint leaves it ``None`` rather than guessing.
    """

    def __init__(
        self,
        base_url: str,
        model: str,
        *,
        api_key: str | None = None,
        timeout: float = 30.0,
        client: httpx.Client | None = None,
        provider: str | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.provider = provider
        self._api_key = api_key
        self._timeout = timeout
        self._client = client or httpx.Client(timeout=timeout)

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def capabilities(self) -> BackendCapabilities:
        # The chat-completions wire format carries tool definitions and a
        # response_format through verbatim, so both are honestly
        # advertised. Streaming is defined in the contract but NOT
        # implemented by this adapter — advertised as False.
        return BackendCapabilities(tool_calling=True, structured_output=True)

    # -- gateway v2 ---------------------------------------------------------

    def generate_request(self, request: GenerationRequest) -> GenerationResult:
        if request.cancel is not None:
            request.cancel.raise_if_cancelled()
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": m.role, "content": m.content} for m in request.resolved_messages()
            ],
            "max_tokens": request.max_new_tokens,
            "temperature": request.temperature,
        }
        if request.tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.parameters,
                    },
                }
                for tool in request.tools
            ]
        if request.response_format is not None:
            payload["response_format"] = request.response_format

        post_kwargs: dict[str, Any] = {}
        if request.timeout is not None:
            post_kwargs["timeout"] = httpx.Timeout(request.timeout)
        started = time.perf_counter()
        try:
            response = self._client.post(
                f"{self.base_url}/chat/completions",
                json=payload,
                headers=self._headers(),
                **post_kwargs,
            )
            response.raise_for_status()
        except httpx.TimeoutException as exc:
            effective = request.timeout if request.timeout is not None else self._timeout
            raise BackendTimeoutError(
                f"external backend request failed: timed out after {effective}s"
            ) from exc
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise error_for_http_status(
                status,
                f"external backend request failed: HTTP {status}",
                retry_after=_parse_retry_after(exc.response.headers.get("retry-after")),
            ) from exc
        except httpx.HTTPError as exc:
            raise BackendUnavailableError(f"external backend request failed: {exc}") from exc
        latency_ms = (time.perf_counter() - started) * 1000.0

        try:
            data = response.json()
            choice = data["choices"][0]
            message = choice["message"]
            raw_calls = message.get("tool_calls") or []
            if "content" not in message and not raw_calls:
                raise KeyError("content")
            completion = message.get("content") or ""
            if not isinstance(completion, str):
                raise TypeError("content is not a string")
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise MalformedResponseError(
                f"external backend returned a malformed response: {exc}"
            ) from exc

        if request.cancel is not None:
            request.cancel.raise_if_cancelled()
        usage = data.get("usage") or {}
        return GenerationResult(
            completion=completion,
            prompt=request.prompt_text(),
            provider=self.provider,
            model_id=str(data.get("model") or self.model),
            usage=TokenUsage.from_dict(usage),
            latency_ms=latency_ms,
            finish_reason=choice.get("finish_reason"),
            tool_calls=tuple(_parse_tool_call(call) for call in raw_calls),
        )

    # -- legacy v1 ----------------------------------------------------------

    def generate(
        self,
        prompt: str,
        *,
        max_new_tokens: int = 64,
        temperature: float = 0.8,
        top_k: int | None = 40,  # noqa: ARG002 - not part of the OpenAI schema
    ) -> dict[str, Any]:
        result = self.generate_request(
            GenerationRequest.from_prompt(
                prompt, max_new_tokens=max_new_tokens, temperature=temperature
            )
        )
        return result.to_legacy_dict()

    def info(self) -> dict[str, Any]:
        return {
            "base_url": self.base_url,
            "model": self.model,
            "kind": "openai-compatible",
            "provider": self.provider,
            "capabilities": self.capabilities().to_dict(),
        }

    def close(self) -> None:
        """Release the underlying HTTP client."""
        self._client.close()


def _parse_retry_after(raw: str | None) -> float | None:
    if raw is None:
        return None
    try:
        return float(raw)
    except ValueError:
        return None  # HTTP-date form: not translated; the kind still carries the signal


def _parse_tool_call(raw: Any) -> ToolCall:
    """Translate one OpenAI-shaped tool_call entry into the contract type."""
    if not isinstance(raw, dict):
        return ToolCall(id=None, name="", raw_arguments=json.dumps(raw))
    function = raw.get("function") or {}
    raw_arguments = function.get("arguments")
    arguments: dict[str, Any] | None = None
    if isinstance(raw_arguments, str):
        try:
            parsed = json.loads(raw_arguments)
            if isinstance(parsed, dict):
                arguments = parsed
        except ValueError:
            arguments = None
    elif isinstance(raw_arguments, dict):
        arguments = raw_arguments
        raw_arguments = json.dumps(raw_arguments)
    return ToolCall(
        id=raw.get("id"),
        name=str(function.get("name", "")),
        arguments=arguments,
        raw_arguments=raw_arguments if isinstance(raw_arguments, str) else None,
    )
