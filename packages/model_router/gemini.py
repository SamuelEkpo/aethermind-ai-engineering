"""Google Gemini adapter — the first direct provider adapter (MMIS-003, MT6).

Samuel's hybrid decision made OpenRouter adapter #1; direct adapters
follow one at a time, each gated on his key/spend approval. Gemini is
first because Google AI Studio's free tier is a genuine $0 tier — no
billing account, free-of-charge input/output within rate limits — so
this adapter activates on a key alone, with no spend decision.

Wire format (Google Generative Language API, verified against
ai.google.dev on 2026-12-09):

* ``POST {base}/models/{model}:generateContent`` with the key in the
  ``x-goog-api-key`` header (never in the URL, never logged).
* Request: ``contents`` (role/parts), ``systemInstruction``,
  ``generationConfig``, ``tools[].functionDeclarations``.
* Response: ``candidates[].content.parts`` (text and ``functionCall``
  parts), ``candidates[].finishReason``, ``usageMetadata``
  (``promptTokenCount`` / ``candidatesTokenCount`` / ``totalTokenCount``)
  and ``modelVersion`` — the model that actually served the request,
  which matters because Google auto-routes deprecated model names to
  their replacements server-side.

Translation notes (honest limits of the gateway contract):

* Function calling is native to Gemini and is translated both ways:
  :class:`ToolDefinition` -> ``functionDeclarations`` and
  ``functionCall`` parts -> :class:`ToolCall`. Gemini calls carry no
  id, so ``ToolCall.id`` is ``None``.
* ``response_format`` is translated to ``generationConfig``'s
  ``responseMimeType`` / ``responseSchema`` for the JSON shapes the
  contract uses; other shapes are ignored, never half-applied.
* The gateway ``Message`` carries text only, so the adapter advertises
  ``vision=False`` even though the models accept image input — no
  capability is claimed that this contract cannot carry. A ``tool``-role
  message likewise has no function name to build a ``functionResponse``
  part from, so tool results pass through as user text.
* Streaming is not implemented by this adapter (advertised ``False``).

Free-tier discipline: the free tier is rate-limited per model, so a
429 is a normal operating condition, not an exception worth retrying
in a storm — the adapter surfaces it as :class:`RateLimitedError`
carrying the provider's ``Retry-After`` hint, and the router's
existing fallback semantics move the request to the next candidate
(e.g. the OpenRouter path).
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterable
from typing import Any

import httpx

from .base import (
    BackendKind,
    BackendTimeoutError,
    BackendUnavailableError,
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
from .router import ModelRouter

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_PROVIDER = "google"

# The free-tier text models, verified against Google's official docs
# (ai.google.dev/gemini-api/docs/models and the per-model pages) on
# 2026-12-09: both are Stable, list a Free Tier column of "Free of
# charge" for input and output, and carry a 1,048,576-token input
# limit. They are also the documented replacements Google auto-routes
# the deprecated ``gemini-2.5-flash`` / ``gemini-2.5-pro`` names to.
GEMINI_FREE_TIER_MODELS: tuple[str, ...] = ("gemini-3.8-flash", "gemini-3.5-flash-lite")


class GeminiBackend:
    """One configured Gemini model behind the gateway contract."""

    def __init__(
        self,
        model: str,
        *,
        api_key: str | None = None,
        timeout: float = 30.0,
        client: httpx.Client | None = None,
        base_url: str = GEMINI_BASE_URL,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.provider = GEMINI_PROVIDER
        self._api_key = api_key
        self._timeout = timeout
        self._client = client or httpx.Client(timeout=timeout)

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["x-goog-api-key"] = self._api_key
        return headers

    def capabilities(self) -> BackendCapabilities:
        # Function calling and structured outputs are native Gemini
        # features and are translated by generate_request below.
        # Vision is False: the gateway Message carries text only, so no
        # image can reach this adapter through the contract today.
        # Streaming is defined in the contract but not implemented here.
        return BackendCapabilities(tool_calling=True, structured_output=True)

    # -- gateway v2 ---------------------------------------------------------

    def generate_request(self, request: GenerationRequest) -> GenerationResult:
        if request.cancel is not None:
            request.cancel.raise_if_cancelled()
        payload = _build_payload(request)

        post_kwargs: dict[str, Any] = {}
        if request.timeout is not None:
            post_kwargs["timeout"] = httpx.Timeout(request.timeout)
        started = time.perf_counter()
        try:
            response = self._client.post(
                f"{self.base_url}/models/{self.model}:generateContent",
                json=payload,
                headers=self._headers(),
                **post_kwargs,
            )
            response.raise_for_status()
        except httpx.TimeoutException as exc:
            effective = request.timeout if request.timeout is not None else self._timeout
            raise BackendTimeoutError(
                f"gemini backend request failed: timed out after {effective}s"
            ) from exc
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise error_for_http_status(
                status,
                f"gemini backend request failed: {_google_error_message(exc.response)}",
                retry_after=_parse_retry_after(exc.response.headers.get("retry-after")),
            ) from exc
        except httpx.HTTPError as exc:
            raise BackendUnavailableError(f"gemini backend request failed: {exc}") from exc
        latency_ms = (time.perf_counter() - started) * 1000.0

        try:
            data = response.json()
        except ValueError as exc:
            raise MalformedResponseError(
                f"gemini backend returned a malformed response: {exc}"
            ) from exc
        completion, tool_calls, finish_reason = _parse_candidate(data, model=self.model)

        if request.cancel is not None:
            request.cancel.raise_if_cancelled()
        usage_metadata = data.get("usageMetadata") or {}
        prompt_tokens = int(usage_metadata.get("promptTokenCount", 0) or 0)
        completion_tokens = int(usage_metadata.get("candidatesTokenCount", 0) or 0)
        return GenerationResult(
            completion=completion,
            prompt=request.prompt_text(),
            provider=self.provider,
            model_id=str(data.get("modelVersion") or self.model),
            usage=TokenUsage(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                # Same convention as TokenUsage.from_dict: derive the
                # total when the provider omits it.
                total_tokens=int(
                    usage_metadata.get("totalTokenCount", prompt_tokens + completion_tokens) or 0
                ),
            ),
            latency_ms=latency_ms,
            finish_reason=finish_reason,
            tool_calls=tool_calls,
        )

    # -- legacy v1 ----------------------------------------------------------

    def generate(
        self,
        prompt: str,
        *,
        max_new_tokens: int = 64,
        temperature: float = 0.8,
        top_k: int | None = 40,
    ) -> dict[str, Any]:
        result = self.generate_request(
            GenerationRequest.from_prompt(
                prompt, max_new_tokens=max_new_tokens, temperature=temperature, top_k=top_k
            )
        )
        return result.to_legacy_dict()

    def info(self) -> dict[str, Any]:
        return {
            "base_url": self.base_url,
            "model": self.model,
            "kind": "gemini",
            "provider": self.provider,
            "capabilities": self.capabilities().to_dict(),
        }

    def close(self) -> None:
        """Release the underlying HTTP client."""
        self._client.close()


def _build_payload(request: GenerationRequest) -> dict[str, Any]:
    """Translate a gateway request into the Gemini wire shape."""
    contents: list[dict[str, Any]] = []
    system_texts: list[str] = []
    for message in request.resolved_messages():
        if message.role == "system":
            system_texts.append(message.content)
        elif message.role == "assistant":
            contents.append({"role": "model", "parts": [{"text": message.content}]})
        else:
            # "user" verbatim; a "tool" result has no function name in
            # the gateway contract to build a functionResponse from, so
            # it passes through as user text (see module docstring).
            contents.append({"role": "user", "parts": [{"text": message.content}]})

    generation_config: dict[str, Any] = {
        "maxOutputTokens": request.max_new_tokens,
        "temperature": request.temperature,
    }
    if request.top_k is not None:
        generation_config["topK"] = request.top_k
    _apply_response_format(generation_config, request.response_format)

    payload: dict[str, Any] = {"contents": contents, "generationConfig": generation_config}
    if system_texts:
        payload["systemInstruction"] = {"parts": [{"text": "\n".join(system_texts)}]}
    if request.tools:
        payload["tools"] = [
            {
                "functionDeclarations": [
                    {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.parameters or {"type": "object", "properties": {}},
                    }
                    for tool in request.tools
                ]
            }
        ]
    return payload


def _apply_response_format(
    generation_config: dict[str, Any], response_format: dict[str, Any] | None
) -> None:
    """Map the contract's JSON response_format shapes onto generationConfig."""
    if not response_format:
        return
    fmt_type = response_format.get("type")
    if fmt_type == "json_object":
        generation_config["responseMimeType"] = "application/json"
    elif fmt_type == "json_schema":
        generation_config["responseMimeType"] = "application/json"
        schema = (response_format.get("json_schema") or {}).get("schema")
        if isinstance(schema, dict):
            generation_config["responseSchema"] = schema


def _parse_candidate(
    data: dict[str, Any], *, model: str
) -> tuple[str, tuple[ToolCall, ...], str | None]:
    """Extract (completion, tool calls, finish reason) from a Gemini response."""
    candidates = data.get("candidates") or []
    if not candidates:
        feedback = data.get("promptFeedback") or {}
        block_reason = feedback.get("blockReason")
        if block_reason:
            raise ProviderError(f"gemini backend blocked the prompt: {block_reason}")
        raise MalformedResponseError("gemini backend returned a malformed response: no candidates")
    candidate = candidates[0]
    parts = (candidate.get("content") or {}).get("parts") or []
    texts: list[str] = []
    tool_calls: list[ToolCall] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        if isinstance(part.get("text"), str):
            texts.append(part["text"])
        function_call = part.get("functionCall")
        if isinstance(function_call, dict):
            args = function_call.get("args")
            tool_calls.append(
                ToolCall(
                    id=None,  # Gemini function calls carry no id.
                    name=str(function_call.get("name", "")),
                    arguments=args if isinstance(args, dict) else None,
                    raw_arguments=json.dumps(args) if args is not None else None,
                )
            )
    return "".join(texts), tuple(tool_calls), candidate.get("finishReason")


def _google_error_message(response: httpx.Response) -> str:
    """The provider's own error message when the body carries one."""
    try:
        error = (response.json() or {}).get("error") or {}
        message = error.get("message")
        if isinstance(message, str) and message:
            return f"HTTP {response.status_code}: {message}"
    except ValueError:
        pass
    return f"HTTP {response.status_code}"


def _parse_retry_after(raw: str | None) -> float | None:
    if raw is None:
        return None
    try:
        return float(raw)
    except ValueError:
        return None  # HTTP-date form: not translated; the kind still carries the signal


def gemini_backend(
    model: str,
    *,
    api_key: str | None = None,
    timeout: float = 30.0,
    client: httpx.Client | None = None,
) -> GeminiBackend:
    """Build the adapter instance for one Gemini model."""
    return GeminiBackend(model, api_key=api_key, timeout=timeout, client=client)


def register_gemini_models(
    router: ModelRouter,
    model_ids: Iterable[str],
    *,
    api_key: str | None = None,
    timeout: float = 30.0,
    client_factory: Callable[[str], httpx.Client | None] | None = None,
) -> list[str]:
    """Register one backend per model id on ``router``; returns the names.

    The registration name for a model is its model id, mirroring the
    OpenRouter adapter's slug naming, so a registry ``(google, model_id)``
    row maps onto exactly one router name.
    """
    names: list[str] = []
    for model_id in model_ids:
        client = client_factory(model_id) if client_factory is not None else None
        router.register(
            model_id,
            GeminiBackend(model_id, api_key=api_key, timeout=timeout, client=client),
            kind=BackendKind.EXTERNAL,
        )
        names.append(model_id)
    return names
