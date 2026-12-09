"""
API protection for the /v1/* surface: API-key auth and rate limiting.

Design (see docs/production-readiness.md §1–§2):

- Clients send their key in the ``X-API-Key`` header. The server is only
  ever configured with SHA-256 *hashes* of valid keys
  (``AETHERMIND_API_KEY_HASHES``), so a leaked environment or config dump
  does not leak usable keys. Generate keys with
  ``scripts/generate_api_key.py``.
- Customer account routes under ``/v1/auth/`` are exempt from API-key
  auth: they are how customers sign up and sign in (JWT sessions — see
  ``apps.api.core.auth``), and they carry their own credential rate
  limiting. Key *management* under that prefix requires a valid JWT,
  enforced by the routes themselves.
- User-minted API keys (created from the dashboard, stored by hash in
  the user store) are accepted through exactly the same hash check as
  env-configured keys; the middleware consults the user store only when
  no env hash matches, and records the key owner's tier on the request
  so quota enforcement prices the key by its account's tier.
- One dual-credential read: ``GET /v1/models`` (the model catalogue)
  also accepts a valid session JWT — it is a read-only catalogue the
  workspace loads on page load, and a valid JWT must never 401 there.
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


def _is_auth_path(path: str) -> bool:
    """Customer-account surface (register/login/JWT key management)."""
    return path == "/v1/auth" or path.startswith("/v1/auth/")


def _is_models_catalogue_path(path: str, method: str) -> bool:
    """GET /v1/models — the model catalogue/status read.

    The workspace's model strip loads this with the session JWT on
    page load. It is a read-only catalogue (no user data), so a valid
    JWT is accepted as well as an API key: a valid JWT must never
    401 here (that 401 is what wiped sessions and caused the
    login redirect loop fixed 2026-12-09). Deliberately one exact
    path + method, like the assistant exemption below.
    """
    return path == "/v1/models" and method.upper() == "GET"


def _is_assistant_path(path: str) -> bool:
    """The public landing-page assistant (POST /v1/assistant/ask only).

    Deliberately a single exact path, not a prefix: the assistant is
    anonymous by design and defends itself with its own per-IP and
    daily limits (see apps.api.routes.assistant). Anything else under
    /v1/assistant/ still requires a key.
    """
    return path == "/v1/assistant/ask"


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
        if (
            not _is_api_path(request.url.path)
            or _is_auth_path(request.url.path)
            or _is_assistant_path(request.url.path)
        ):
            return await call_next(request)

        if not self.enabled:
            response = await call_next(request)
            # Make the disabled state observable, not just logged.
            response.headers[AUTH_DISABLED_HEADER] = "disabled"
            return response

        # Model catalogue: a valid session JWT is an accepted
        # credential too (see _is_models_catalogue_path). An invalid
        # or absent JWT falls through to the API-key check below.
        if _is_models_catalogue_path(request.url.path, request.method):
            user = self._match_session_jwt(request)
            if user is not None:
                request.state.user_id = user
                return await call_next(request)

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
        if matched is not None:
            request.state.api_key_id = key_id_for_hash(matched)
            return await call_next(request)

        # No env-configured key matched: fall back to user-minted keys
        # (dashboard-created, stored by hash in the user store). A store
        # failure must read as "invalid key", never as a 500 or an allow.
        user_match = self._match_user_key(request, presented_hash)
        if user_match is not None:
            key_id, user_id, tier = user_match
            request.state.api_key_id = key_id
            request.state.user_id = user_id
            request.state.key_tier = tier
            return await call_next(request)

        log.warning("api_key_rejected", path=request.url.path)
        return _unauthorized("Invalid API key.")

    @staticmethod
    def _match_session_jwt(request: Request) -> str | None:
        """Validate the Bearer session JWT; returns the user id or None.

        Uses the same validation as the /v1/auth/* surface (signature,
        expiry, active user, session-invalidation cutoff). Any failure
        reads as "no JWT", never as an allow or a 500.
        """
        try:
            from apps.api.core.auth import get_current_user

            return get_current_user(request).id
        except Exception:  # noqa: BLE001 - invalid/absent JWT falls through
            return None

    @staticmethod
    def _match_user_key(request: Request, presented_hash: str) -> tuple[str, str, str] | None:
        """Look a presented key's hash up in the user store.

        Returns (key_id, user_id, tier) for a live user key, else None.
        """
        try:
            from apps.api.core.auth import get_user_store

            store = get_user_store(request)
            record = store.get_user_key_by_hash(presented_hash)
            if record is None or record.revoked:
                return None
            user = store.get_user_by_id(record.user_id)
            if user is None or not user.is_active:
                return None
            return record.key_id, user.id, user.tier
        except Exception as exc:  # store down, app state not ready, ...
            log.warning("user_key_lookup_failed", error=repr(exc))
            return None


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


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Baseline security headers on every API response (audit L-1).

    The static site already serves HSTS + nosniff; the API served
    none. Deliberately NOT set: Content-Security-Policy — the API is
    JSON consumed programmatically, and a strict CSP would break the
    bundled Swagger UI at /docs (inline scripts) for no consumer
    benefit. X-Frame-Options: DENY is safe here for the same reason:
    nothing legitimate frames the API or its docs.
    """

    _HEADERS = {
        "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "X-Frame-Options": "DENY",
    }

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        for name, value in self._HEADERS.items():
            response.headers.setdefault(name, value)
        return response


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
    "SecurityHeadersMiddleware",
    "hash_api_key",
    "key_id_for_hash",
    "warn_if_auth_disabled",
]
