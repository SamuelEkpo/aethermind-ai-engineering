"""
API protection for the /v1/* surface: API-key auth and rate limiting.

Design (see docs/production-readiness.md §1–§2):

- Clients send their key in the ``X-API-Key`` header. The server is only
  ever configured with SHA-256 *hashes* of valid keys
  (``AETHERMIND_API_KEY_HASHES``), so a leaked environment or config dump
  does not leak usable keys. Generate keys with
  ``scripts/generate_api_key.py``.
- Public routes: everything outside ``/v1`` — ``/health`` (liveness),
  ``/health/ready`` (readiness; deliberately public so load balancers and
  uptime monitors can poll it — it exposes only coarse dependency status,
  the same information ``/health`` already implies) and the FastAPI docs
  (``/docs``, ``/openapi.json``, ``/redoc``).
- If no key hashes are configured, auth is DISABLED: the app logs a loud
  startup warning and marks ``/v1`` responses with an
  ``X-AetherMind-Auth: disabled`` header. That mode exists for local
  development only; it is never presented as protection.
- Rate limiting is a per-identity sliding window held in memory: per API
  key when a key is presented (keyed by the key's hash, so invalid keys
  get their own bucket and brute force is throttled too), otherwise per
  client IP. In-memory means single-instance only — limits are per
  process and reset on restart. Redis is the upgrade path once the API
  runs on more than one instance (audit §2/§4).
"""

from __future__ import annotations

import hashlib
import hmac
import math
import threading
import time
from collections import defaultdict, deque

import structlog
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp

log = structlog.get_logger(__name__)

API_KEY_HEADER = "X-API-Key"
AUTH_DISABLED_HEADER = "X-AetherMind-Auth"


def hash_api_key(key: str) -> str:
    """SHA-256 hex digest of a plaintext API key — the only stored form."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def key_id_for_hash(key_hash: str) -> str:
    """Short, non-secret identifier for a key (safe for logs and state)."""
    return key_hash[:12]


def _is_api_path(path: str) -> bool:
    return path == "/v1" or path.startswith("/v1/")


def _unauthorized(detail: str) -> JSONResponse:
    return JSONResponse(
        status_code=401,
        content={"detail": detail},
        headers={"WWW-Authenticate": "ApiKey"},
    )


class ApiKeyAuthMiddleware(BaseHTTPMiddleware):
    """Require a valid X-API-Key on /v1/* when key hashes are configured."""

    def __init__(self, app: ASGIApp, key_hashes: frozenset[str]) -> None:
        super().__init__(app)
        self._key_hashes = key_hashes

    @property
    def enabled(self) -> bool:
        return bool(self._key_hashes)

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        if not _is_api_path(request.url.path):
            return await call_next(request)

        if not self.enabled:
            response = await call_next(request)
            # Make the disabled state observable, not just logged.
            response.headers[AUTH_DISABLED_HEADER] = "disabled"
            return response

        presented = request.headers.get(API_KEY_HEADER)
        if not presented:
            return _unauthorized("Missing API key. Provide your key in the X-API-Key header.")

        presented_hash = hash_api_key(presented)
        # Compare against every configured hash without early exit so the
        # timing does not reveal which position matched.
        matched: str | None = None
        for candidate in self._key_hashes:
            if hmac.compare_digest(presented_hash, candidate):
                matched = candidate
        if matched is None:
            log.warning("api_key_rejected", path=request.url.path)
            return _unauthorized("Invalid API key.")

        request.state.api_key_id = key_id_for_hash(matched)
        return await call_next(request)


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Sliding-window rate limit for /v1/*, per API key or per client IP."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        max_requests: int,
        window_seconds: int,
        enabled: bool = True,
    ) -> None:
        super().__init__(app)
        self._max_requests = max_requests
        self._window = float(window_seconds)
        self._enabled = enabled
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def _identity(self, request: Request) -> str:
        presented = request.headers.get(API_KEY_HEADER)
        if presented:
            return f"key:{hash_api_key(presented)[:16]}"
        client = request.client
        return f"ip:{client.host if client else 'unknown'}"

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        if not self._enabled or not _is_api_path(request.url.path):
            return await call_next(request)

        identity = self._identity(request)
        now = time.monotonic()
        with self._lock:
            bucket = self._hits[identity]
            cutoff = now - self._window
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self._max_requests:
                retry_after = max(1, math.ceil(bucket[0] + self._window - now))
            else:
                bucket.append(now)
                retry_after = 0

        if retry_after:
            log.warning("rate_limit_exceeded", identity=identity, path=request.url.path)
            return JSONResponse(
                status_code=429,
                content={
                    "detail": (
                        "Rate limit exceeded: "
                        f"{self._max_requests} requests per "
                        f"{int(self._window)}s. Retry after {retry_after}s."
                    )
                },
                headers={"Retry-After": str(retry_after)},
            )
        return await call_next(request)


def warn_if_auth_disabled(auth_enabled: bool) -> None:
    """One loud, unmissable startup signal when /v1 is unprotected."""
    if auth_enabled:
        log.info("api_auth_enabled", scheme="X-API-Key (SHA-256 hashes)")
    else:
        log.warning(
            "api_auth_DISABLED: no API key hashes configured "
            "(AETHERMIND_API_KEY_HASHES is empty), so all /v1/* routes are "
            "OPEN. This is for local development only — never run a "
            "public deployment in this state."
        )


__all__ = [
    "API_KEY_HEADER",
    "AUTH_DISABLED_HEADER",
    "ApiKeyAuthMiddleware",
    "RateLimitMiddleware",
    "hash_api_key",
    "key_id_for_hash",
    "warn_if_auth_disabled",
]
