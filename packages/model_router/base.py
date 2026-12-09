"""Shared types for the model router."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable


class BackendKind(StrEnum):
    """Whether a backend is the project's own model or an external integration.

    The README requires the custom model to be evaluable independently of
    external integrations, so every result carries its backend kind.
    """

    CUSTOM = "custom"
    EXTERNAL = "external"


class RouterError(Exception):
    """Base class for router errors."""


class UnknownBackendError(RouterError):
    """Requested a backend name that is not registered."""


class ErrorKind(StrEnum):
    """Normalized failure classes for the gateway contract (MMIS-001).

    Provider-specific HTTP statuses and transport errors are mapped onto
    these kinds at the adapter boundary, so callers never have to know
    which provider produced a failure to decide what to do about it.
    """

    TIMEOUT = "timeout"
    RATE_LIMITED = "rate_limited"
    AUTH = "auth"
    PROVIDER_ERROR = "provider_error"
    UNAVAILABLE = "unavailable"
    MALFORMED = "malformed"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


class BackendError(RouterError):
    """A backend failed to produce a completion.

    Carries the normalized ``kind`` (see :class:`ErrorKind`) plus the
    provider's HTTP status / retry hint when there is one. The taxonomy
    subclasses below fix the kind; a plain ``BackendError`` is ``UNKNOWN``.
    """

    kind: ErrorKind = ErrorKind.UNKNOWN

    def __init__(
        self,
        message: str,
        *,
        kind: ErrorKind | None = None,
        status_code: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        if kind is not None:
            self.kind = kind
        self.status_code = status_code
        self.retry_after = retry_after


class BackendTimeoutError(BackendError):
    """The provider did not respond within the configured timeout."""

    kind = ErrorKind.TIMEOUT


class RateLimitedError(BackendError):
    """The provider rejected the request with HTTP 429."""

    kind = ErrorKind.RATE_LIMITED


class BackendAuthError(BackendError):
    """The provider rejected the credentials (HTTP 401/403)."""

    kind = ErrorKind.AUTH


class ProviderError(BackendError):
    """The provider returned an error response (HTTP 4xx/5xx)."""

    kind = ErrorKind.PROVIDER_ERROR


class BackendUnavailableError(BackendError):
    """The provider could not be reached at all (connect/transport failure)."""

    kind = ErrorKind.UNAVAILABLE


class MalformedResponseError(BackendError):
    """The provider responded, but the body did not match the contract."""

    kind = ErrorKind.MALFORMED


class BackendCancelledError(BackendError):
    """The caller cancelled the request via its CancelToken."""

    kind = ErrorKind.CANCELLED


def error_for_http_status(
    status_code: int,
    message: str,
    *,
    retry_after: float | None = None,
) -> BackendError:
    """Map an HTTP status onto the normalized taxonomy."""
    if status_code == 429:
        return RateLimitedError(message, status_code=status_code, retry_after=retry_after)
    if status_code in (401, 403):
        return BackendAuthError(message, status_code=status_code)
    if status_code == 408:
        return BackendTimeoutError(message, status_code=status_code)
    return ProviderError(message, status_code=status_code)


class NoBackendAvailableError(RouterError):
    """Every candidate backend failed (or none are registered)."""

    def __init__(self, message: str, failures: dict[str, str] | None = None) -> None:
        super().__init__(message)
        self.failures: dict[str, str] = failures or {}


@runtime_checkable
class GenerationBackend(Protocol):
    """Anything that can turn a prompt into a completion.

    ``InferenceEngine`` satisfies this protocol as-is.
    """

    def generate(
        self,
        prompt: str,
        *,
        max_new_tokens: int = 64,
        temperature: float = 0.8,
        top_k: int | None = 40,
    ) -> dict[str, Any]: ...

    def info(self) -> dict[str, Any]: ...


@dataclass(frozen=True)
class RoutingPolicy:
    """Declarative routing rules.

    Attributes:
        default: backend used when nothing more specific applies.
        fallbacks: tried in order if the chosen backend fails.
        task_routes: maps a task label (e.g. ``"explain"``) to a backend name.
    """

    default: str
    fallbacks: tuple[str, ...] = ()
    task_routes: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class RegisteredBackend:
    name: str
    backend: GenerationBackend
    kind: BackendKind
