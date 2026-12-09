"""Model router: pick a backend per request and fall back on failure."""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

from .base import (
    BackendCancelledError,
    BackendError,
    BackendKind,
    GenerationBackend,
    NoBackendAvailableError,
    RegisteredBackend,
    RoutingPolicy,
    UnknownBackendError,
)
from .gateway import (
    GenerationChunk,
    GenerationRequest,
    GenerationResult,
    StreamingUnsupportedError,
    backend_capabilities,
    run_request,
)


class ModelRouter:
    """Registry of generation backends plus a routing policy.

    Resolution order for a request:
      1. an explicit ``model=`` name (no fallback: the caller asked for it),
      2. the policy's ``task_routes[task]`` if a task is given,
      3. the policy default.
    Cases 2 and 3 then fall through the policy's ``fallbacks`` on BackendError.
    """

    def __init__(self, policy: RoutingPolicy | None = None) -> None:
        self._backends: dict[str, RegisteredBackend] = {}
        self._policy = policy

    # -- registration -------------------------------------------------------

    def register(
        self,
        name: str,
        backend: GenerationBackend,
        *,
        kind: BackendKind = BackendKind.CUSTOM,
    ) -> None:
        if not name:
            raise ValueError("backend name must be non-empty")
        if name in self._backends:
            raise ValueError(f"backend already registered: {name}")
        self._backends[name] = RegisteredBackend(name=name, backend=backend, kind=kind)

    def set_policy(self, policy: RoutingPolicy) -> None:
        for name in (policy.default, *policy.fallbacks, *policy.task_routes.values()):
            self._require(name)
        self._policy = policy

    @property
    def names(self) -> list[str]:
        return list(self._backends)

    def _require(self, name: str) -> RegisteredBackend:
        try:
            return self._backends[name]
        except KeyError:
            raise UnknownBackendError(f"unknown backend: {name}") from None

    # -- routing ------------------------------------------------------------

    def candidates(self, *, model: str | None = None, task: str | None = None) -> list[str]:
        """Ordered backend names to try for a request."""
        if model is not None:
            return [self._require(model).name]

        if self._policy is None:
            if not self._backends:
                raise NoBackendAvailableError("no backends registered")
            return [next(iter(self._backends))]

        primary = self._policy.default
        if task is not None and task in self._policy.task_routes:
            primary = self._policy.task_routes[task]
        return list(dict.fromkeys([primary, *self._policy.fallbacks]))

    def generate(
        self,
        prompt: str,
        *,
        model: str | None = None,
        task: str | None = None,
        max_new_tokens: int = 64,
        temperature: float = 0.8,
        top_k: int | None = 40,
    ) -> dict[str, Any]:
        """Generate via the first healthy candidate; tag the result with provenance.

        The v1 dict shape is unchanged; v2 traceability fields
        (``provider``, ``model_id``, ``usage``, ``latency_ms``) are added
        whenever the serving backend supplies them (MMIS-001).
        """
        failures: dict[str, str] = {}
        for name in self.candidates(model=model, task=task):
            entry = self._require(name)
            started = time.perf_counter()
            try:
                result = entry.backend.generate(
                    prompt,
                    max_new_tokens=max_new_tokens,
                    temperature=temperature,
                    top_k=top_k,
                )
            except BackendError as exc:
                failures[name] = str(exc)
                continue
            latency_ms = (time.perf_counter() - started) * 1000.0
            enriched: dict[str, Any] = {
                **result,
                "model": name,
                "backend_kind": entry.kind.value,
                "fallback_used": bool(failures),
                "failed_backends": list(failures),
                "provider": result.get("provider"),
                "model_id": result.get("model_id"),
                "latency_ms": result.get("latency_ms", latency_ms),
            }
            if not isinstance(enriched.get("usage"), dict):
                enriched["usage"] = {
                    "prompt_tokens": result.get("prompt_tokens", 0),
                    "completion_tokens": result.get("completion_tokens", 0),
                    "total_tokens": result.get("total_tokens", 0),
                }
            return enriched
        raise NoBackendAvailableError(
            "all candidate backends failed: " + "; ".join(f"{k}: {v}" for k, v in failures.items()),
            failures,
        )

    # -- gateway v2 -----------------------------------------------------------

    def generate_request(
        self,
        request: GenerationRequest,
        *,
        model: str | None = None,
        task: str | None = None,
    ) -> GenerationResult:
        """Gateway v2 dispatch: same resolution/fallback semantics as ``generate``.

        Returns the structured result with router provenance stamped on
        it; failures are recorded with their normalized error kind.
        """
        failures: dict[str, BackendError] = {}
        for name in self.candidates(model=model, task=task):
            entry = self._require(name)
            try:
                result = run_request(entry.backend, request)
            except BackendCancelledError:
                raise  # caller intent, not a backend failure: never fall back
            except BackendError as exc:
                failures[name] = exc
                continue
            result.backend = name
            result.backend_kind = entry.kind.value
            result.fallback_used = bool(failures)
            result.failed_backends = tuple(failures)
            result.failures = {
                failed: f"{exc.kind.value}: {exc}" for failed, exc in failures.items()
            }
            return result
        raise NoBackendAvailableError(
            "all candidate backends failed: " + "; ".join(f"{k}: {v}" for k, v in failures.items()),
            {name: str(exc) for name, exc in failures.items()},
        )

    def generate_stream(
        self,
        request: GenerationRequest,
        *,
        model: str | None = None,
        task: str | None = None,
    ) -> Iterator[GenerationChunk]:
        """Stream via the first candidate that advertises streaming support.

        The streaming contract exists (MMIS-001) but no current adapter
        implements it; when no candidate advertises the capability this
        raises :class:`StreamingUnsupportedError` instead of silently
        falling back to a buffered response. A streaming backend that
        fails before its first chunk falls through to the next candidate.
        """
        failures: dict[str, str] = {}
        for name in self.candidates(model=model, task=task):
            entry = self._require(name)
            if not backend_capabilities(entry.backend).streaming:
                failures[name] = "streaming not supported by this backend"
                continue
            stream_fn = getattr(entry.backend, "generate_stream", None)
            if not callable(stream_fn):
                failures[name] = "streaming advertised but generate_stream is missing"
                continue
            try:
                iterator = iter(stream_fn(request))
                first = next(iterator)
            except StopIteration:
                return
            except BackendCancelledError:
                raise
            except BackendError as exc:
                failures[name] = str(exc)
                continue
            yield first
            yield from iterator
            return
        raise StreamingUnsupportedError(
            "no candidate backend supports streaming: "
            + "; ".join(f"{k}: {v}" for k, v in failures.items())
        )

    def describe(self) -> list[dict[str, Any]]:
        """Static description of registered backends (for a /v1/models endpoint)."""
        return [
            # Router-owned fields go last so a backend's own info() can never override them.
            {**e.backend.info(), "name": e.name, "kind": e.kind.value}
            for e in self._backends.values()
        ]
