"""Gateway contract v2 — the provider-neutral model interface (MMIS-001).

Rev 3.0 makes the Multi-Model Intelligence Layer a core subsystem: AetherMind
Core talks to *this* contract, and each provider sits behind an adapter that
translates its wire format into these types. Provider-specific shapes never
cross the adapter boundary.

The v2 contract is additive over the v1 prompt->dict protocol in
``base.GenerationBackend``:

* :class:`GenerationRequest` carries a message list, tool definitions and a
  structured-output format (all pass-through translation surface — a backend
  that cannot honour them says so via :class:`BackendCapabilities`), plus
  per-request timeout and cancellation plumbing.
* :class:`GenerationResult` is the structured result: the completion, the
  serving provider + model identity, and the token usage — the fields the
  v1 call sites used to throw away (MMIS audit §1.3/§3.3). It converts back
  to the legacy dict shape with :meth:`GenerationResult.to_legacy_dict`, so
  existing callers keep working unchanged.
* Streaming is part of the contract (:class:`StreamingBackend`,
  :class:`GenerationChunk`) but is **not implemented by any current
  adapter**: every backend advertises ``streaming=False`` in its
  capabilities until an adapter lands real streaming. The router raises
  :class:`StreamingUnsupportedError` rather than silently degrading.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from .base import BackendCancelledError, BackendError, ErrorKind, GenerationBackend


@dataclass(frozen=True)
class Message:
    """One chat message. ``role`` is provider-neutral (system/user/assistant/tool)."""

    role: str
    content: str


@dataclass(frozen=True)
class ToolDefinition:
    """A tool the model may call. Translated to each provider's schema by its adapter."""

    name: str
    description: str = ""
    parameters: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ToolCall:
    """A tool invocation requested by the model.

    ``arguments`` is the parsed JSON argument object when the provider's
    payload parses; the verbatim string is preserved in ``raw_arguments``
    either way, so nothing the provider sent is lost in translation.
    """

    id: str | None
    name: str
    arguments: dict[str, Any] | None = None
    raw_arguments: str | None = None


@dataclass(frozen=True)
class TokenUsage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> TokenUsage:
        data = data or {}
        prompt = int(data.get("prompt_tokens", 0) or 0)
        completion = int(data.get("completion_tokens", 0) or 0)
        total = int(data.get("total_tokens", prompt + completion) or 0)
        return cls(prompt_tokens=prompt, completion_tokens=completion, total_tokens=total)

    def to_dict(self) -> dict[str, int]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
        }


@dataclass(frozen=True)
class BackendCapabilities:
    """What an adapter can actually honour — the MMIS-002 boolean shape.

    ``to_dict`` emits the registry/API spelling (``toolCalling`` etc.);
    the dataclass fields stay Pythonic.
    """

    text: bool = True
    vision: bool = False
    tool_calling: bool = False
    structured_output: bool = False
    streaming: bool = False

    def to_dict(self) -> dict[str, bool]:
        return {
            "text": self.text,
            "vision": self.vision,
            "toolCalling": self.tool_calling,
            "structuredOutput": self.structured_output,
            "streaming": self.streaming,
        }


class CancelToken:
    """Cooperative cancellation for a generation request.

    Adapters check the token before dispatch and after the response
    arrives; a synchronous HTTP call already in flight cannot be aborted
    mid-flight, so cancellation is best-effort at those checkpoints (the
    per-request timeout remains the hard bound).
    """

    def __init__(self) -> None:
        self._event = threading.Event()

    def cancel(self) -> None:
        self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def raise_if_cancelled(self) -> None:
        if self.cancelled:
            raise BackendCancelledError("generation request cancelled by caller")


@dataclass(frozen=True)
class GenerationRequest:
    """A provider-neutral generation request.

    Give either ``prompt`` (the v1 shape) or ``messages``; ``messages``
    wins when both are set. ``tools`` / ``response_format`` are translated
    by adapters whose capabilities advertise them and are ignored (never
    silently half-applied) by text-only backends reached through the
    legacy adaptation path.
    """

    prompt: str | None = None
    messages: tuple[Message, ...] = ()
    max_new_tokens: int = 64
    temperature: float = 0.8
    top_k: int | None = 40
    tools: tuple[ToolDefinition, ...] = ()
    response_format: dict[str, Any] | None = None
    timeout: float | None = None
    cancel: CancelToken | None = None

    @classmethod
    def from_prompt(cls, prompt: str, **kwargs: Any) -> GenerationRequest:
        return cls(prompt=prompt, **kwargs)

    def resolved_messages(self) -> tuple[Message, ...]:
        if self.messages:
            return self.messages
        return (Message(role="user", content=self.prompt or ""),)

    def prompt_text(self) -> str:
        """Lossy flattening for text-only backends (the v1 protocol).

        A single message flattens to its content verbatim — identical to
        the v1 prompt. Multiple messages flatten to ``role: content``
        lines; structure beyond that is the adapter's job, not this
        fallback's.
        """
        messages = self.resolved_messages()
        if len(messages) == 1:
            return messages[0].content
        return "\n".join(f"{m.role}: {m.content}" for m in messages)


@dataclass
class GenerationResult:
    """Structured generation result — the traceability carrier (Rev 3.0 §9).

    ``backend`` / ``backend_kind`` / ``fallback_used`` / ``failed_backends``
    are stamped by the router; ``provider`` / ``model_id`` / ``usage`` /
    ``latency_ms`` come from the serving adapter. A plan or request record
    persisted from this object names the true provider and model — closing
    the audit's "``model_provider`` is always None" defect.
    """

    completion: str
    prompt: str = ""
    provider: str | None = None
    model_id: str | None = None
    backend: str | None = None
    backend_kind: str | None = None
    usage: TokenUsage = field(default_factory=TokenUsage)
    latency_ms: float | None = None
    finish_reason: str | None = None
    tool_calls: tuple[ToolCall, ...] = ()
    fallback_used: bool = False
    failed_backends: tuple[str, ...] = ()
    failures: dict[str, str] = field(default_factory=dict)

    @property
    def text(self) -> str:
        """Legacy ``text`` semantics: the prompt with the completion appended."""
        return self.prompt + self.completion

    def to_legacy_dict(self) -> dict[str, Any]:
        """The v1 result dict, enriched with the v2 traceability fields."""
        return {
            "prompt": self.prompt,
            "text": self.text,
            "completion": self.completion,
            "prompt_tokens": self.usage.prompt_tokens,
            "completion_tokens": self.usage.completion_tokens,
            "total_tokens": self.usage.total_tokens,
            "provider": self.provider,
            "model_id": self.model_id,
            "usage": self.usage.to_dict(),
            "latency_ms": self.latency_ms,
            "finish_reason": self.finish_reason,
            "tool_calls": [
                {
                    "id": call.id,
                    "name": call.name,
                    "arguments": call.arguments,
                    "raw_arguments": call.raw_arguments,
                }
                for call in self.tool_calls
            ],
        }


@dataclass(frozen=True)
class GenerationChunk:
    """One streamed delta. Part of the contract; no adapter emits these yet."""

    text: str = ""
    finish_reason: str | None = None
    usage: TokenUsage | None = None


@runtime_checkable
class StreamingBackend(Protocol):
    """A backend that can stream. Checked structurally by the router."""

    def generate_stream(self, request: GenerationRequest) -> Iterator[GenerationChunk]: ...


class StreamingUnsupportedError(BackendError):
    """No candidate backend advertises streaming support."""

    kind = ErrorKind.UNAVAILABLE


def backend_capabilities(backend: GenerationBackend) -> BackendCapabilities:
    """The backend's advertised capabilities (text-only default for v1 backends)."""
    fn = getattr(backend, "capabilities", None)
    if callable(fn):
        caps = fn()
        if isinstance(caps, BackendCapabilities):
            return caps
    return BackendCapabilities()


def run_request(backend: GenerationBackend, request: GenerationRequest) -> GenerationResult:
    """Run one request against one backend, v2-native or via the v1 protocol.

    A backend with a ``generate_request`` method is called directly. Any
    other backend is adapted: the request flattens to a prompt (see
    :meth:`GenerationRequest.prompt_text`) and the legacy dict is wrapped
    into a :class:`GenerationResult`, keeping whatever identity/usage
    fields the dict carries.
    """
    if request.cancel is not None:
        request.cancel.raise_if_cancelled()
    fn = getattr(backend, "generate_request", None)
    if callable(fn):
        result = fn(request)
        if not isinstance(result, GenerationResult):
            raise TypeError(
                f"{type(backend).__name__}.generate_request must return GenerationResult"
            )
        return result
    started = time.perf_counter()
    data = backend.generate(
        request.prompt_text(),
        max_new_tokens=request.max_new_tokens,
        temperature=request.temperature,
        top_k=request.top_k,
    )
    latency_ms = (time.perf_counter() - started) * 1000.0
    usage = data.get("usage")
    return GenerationResult(
        completion=str(data.get("completion", "")),
        prompt=str(data.get("prompt", request.prompt_text())),
        provider=data.get("provider"),
        model_id=data.get("model_id"),
        usage=TokenUsage.from_dict(usage)
        if isinstance(usage, dict)
        else TokenUsage.from_dict(data),
        latency_ms=data.get("latency_ms", latency_ms),
        finish_reason=data.get("finish_reason"),
    )
