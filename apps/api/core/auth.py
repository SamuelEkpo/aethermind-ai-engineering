"""Customer accounts: password hashing, JWT sessions, auth dependencies.

Design (see docs/customer-accounts.md):

- **Passwords** are hashed with bcrypt (cost 12). Plaintext passwords
  are never stored, logged, or returned; the user store only ever sees
  the hash.
- **Sessions** are stateless JWTs (HS256, signed with ``SECRET_KEY``),
  with a short lifetime (``ACCESS_TOKEN_EXPIRE_MINUTES``, 60 by
  default). There is no server-side session table: logout means the
  client discards the token, and a token stays technically valid until
  it expires — that trade-off is documented, not hidden. The web
  dashboard keeps the token in ``localStorage`` on the site origin and
  sends it as ``Authorization: Bearer …``; an httpOnly cookie is not
  usable here because the site and the API are different origins and
  CORS credentials stay disabled (see main.py).
- **Login/register rate limiting**: a dedicated in-memory sliding
  window (per client IP, and per IP+email) sits on top of the general
  /v1 limiter — same single-instance caveat as
  ``apps.api.core.security``.
- **No user enumeration**: unknown email and wrong password produce the
  identical 401, and the unknown-email path still pays a bcrypt verify
  against a dummy hash so the timing does not trivially reveal which
  case occurred.
"""

from __future__ import annotations

import math
import re
import secrets
import threading
import time
import uuid
from collections import defaultdict, deque
from datetime import UTC, datetime, timedelta
from typing import cast

import bcrypt
import jwt
import structlog
from fastapi import HTTPException, Request

from apps.api.core import persistence
from apps.api.core.config import settings
from apps.api.core.persistence import UserRecord, UserStoreFacade
from apps.api.core.security import hash_api_key, key_id_for_hash

log = structlog.get_logger(__name__)

_JWT_ALGORITHM = "HS256"
_TOKEN_TYPE = "access"
# A real bcrypt hash of a throwaway password, computed once at import:
# verifying against it keeps unknown-email logins as expensive as
# wrong-password logins (timing side-channel hygiene).
_DUMMY_HASH = bcrypt.hashpw(b"aethermind-dummy-password", bcrypt.gensalt()).decode("ascii")

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 200  # sanity bound on the character count
# bcrypt silently ignores everything past 72 BYTES, so two passwords
# sharing a 72-byte prefix would be equivalent (audit L-4). New and
# changed passwords are capped at 72 UTF-8 bytes; verification is
# unchanged, so passwords set before this cap keep working exactly
# as they did (with the same truncation semantics they were created
# under).
MAX_PASSWORD_BYTES = 72


# ---------------------------------------------------------------------------
# Store access
# ---------------------------------------------------------------------------


def get_user_store(request: Request) -> UserStoreFacade:
    """The app's user store, lazily built over the shared backend.

    The lifespan builds the usage store first and derives the user
    store from the same backend (one database engine); when lifespan
    did not run (tests constructing the app directly) the store is
    built on demand via ``persistence.build_store`` — which the test
    conftest pins to the in-memory backend.
    """
    store = getattr(request.app.state, "user_store", None)
    if store is not None:
        return cast("UserStoreFacade", store)
    usage_store = getattr(request.app.state, "usage_store", None)
    if usage_store is not None:
        store = UserStoreFacade(usage_store.backend)
    else:
        store = UserStoreFacade(persistence.build_store(settings).backend)
    request.app.state.user_store = store
    return store


# ---------------------------------------------------------------------------
# Passwords
# ---------------------------------------------------------------------------


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("ascii")


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        return False


def validate_email(email: str) -> str:
    """Normalise (trim + lowercase) and validate an email; 422 when invalid."""
    normalised = email.strip().lower()
    if len(normalised) > 320 or not EMAIL_RE.match(normalised):
        raise HTTPException(status_code=422, detail="Enter a valid email address.")
    return normalised


def validate_password(password: str) -> None:
    if not (MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH):
        raise HTTPException(
            status_code=422,
            detail=f"Password must be between {MIN_PASSWORD_LENGTH} and "
            f"{MAX_PASSWORD_LENGTH} characters.",
        )
    if len(password.encode("utf-8")) > MAX_PASSWORD_BYTES:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Password must be at most {MAX_PASSWORD_BYTES} bytes when "
                "UTF-8 encoded (bcrypt ignores anything beyond that)."
            ),
        )


# ---------------------------------------------------------------------------
# JWT sessions
# ---------------------------------------------------------------------------


def create_access_token(user: UserRecord) -> str:
    now = datetime.now(UTC)
    payload = {
        "sub": user.id,
        "email": user.email,
        "type": _TOKEN_TYPE,
        "iat": now,
        "exp": now + timedelta(minutes=settings.access_token_expire_minutes),
    }
    return jwt.encode(payload, settings.secret_key, algorithm=_JWT_ALGORITHM)


def _decode_access_token(token: str) -> dict[str, object]:
    try:
        payload = jwt.decode(token, settings.secret_key, algorithms=[_JWT_ALGORITHM])
    except jwt.PyJWTError as exc:
        raise HTTPException(status_code=401, detail="Invalid or expired session.") from exc
    if payload.get("type") != _TOKEN_TYPE:
        raise HTTPException(status_code=401, detail="Invalid or expired session.")
    return payload


def get_current_user(request: Request) -> UserRecord:
    """Resolve the Bearer JWT to an active user; uniform 401 otherwise."""
    header = request.headers.get("Authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(status_code=401, detail="Not authenticated.")
    payload = _decode_access_token(token.strip())
    user_id = payload.get("sub")
    if not isinstance(user_id, str):
        raise HTTPException(status_code=401, detail="Invalid or expired session.")
    store = get_user_store(request)
    user = store.get_user_by_id(user_id)
    if user is None or not user.is_active:
        raise HTTPException(status_code=401, detail="Invalid or expired session.")
    # Session invalidation (logout-all / password change): tokens issued
    # before the recorded cutoff are dead, even if unexpired. Compared
    # at whole-second granularity (JWT iat is whole seconds): a token
    # minted in the same second as the invalidation survives, so a
    # fresh login immediately after a logout-all is never stillborn;
    # anything older dies.
    valid_after = store.get_tokens_valid_after(user_id)
    if valid_after is not None:
        iat = payload.get("iat")
        cutoff = int(datetime.fromisoformat(valid_after).timestamp())
        if not isinstance(iat, (int, float)) or int(iat) < cutoff:
            raise HTTPException(status_code=401, detail="Invalid or expired session.")
    return user


def invalidate_sessions(request: Request, user_id: str) -> None:
    """Kill every session issued so far for this user (stateless-JWT style)."""
    get_user_store(request).set_tokens_valid_after(user_id, datetime.now(UTC).isoformat())


# ---------------------------------------------------------------------------
# TOTP login challenges
# ---------------------------------------------------------------------------

_CHALLENGE_TYPE = "totp_challenge"
CHALLENGE_TTL_MINUTES = 5


def create_totp_challenge(user: UserRecord) -> str:
    """A short-lived, single-purpose token: password proven, TOTP pending."""
    now = datetime.now(UTC)
    payload = {
        "sub": user.id,
        "type": _CHALLENGE_TYPE,
        "iat": now,
        "exp": now + timedelta(minutes=CHALLENGE_TTL_MINUTES),
    }
    return jwt.encode(payload, settings.secret_key, algorithm=_JWT_ALGORITHM)


def decode_totp_challenge(token: str) -> str:
    """Return the user id a challenge token names; uniform 401 otherwise."""
    try:
        payload = jwt.decode(token, settings.secret_key, algorithms=[_JWT_ALGORITHM])
    except jwt.PyJWTError as exc:
        raise HTTPException(status_code=401, detail="Invalid or expired code.") from exc
    if payload.get("type") != _CHALLENGE_TYPE:
        raise HTTPException(status_code=401, detail="Invalid or expired code.")
    user_id = payload.get("sub")
    if not isinstance(user_id, str):
        raise HTTPException(status_code=401, detail="Invalid or expired code.")
    return user_id


# ---------------------------------------------------------------------------
# Login/register rate limiting
# ---------------------------------------------------------------------------


class AuthRateLimiter:
    """Sliding-window limiter for credential endpoints (per IP and IP+email)."""

    def __init__(self, *, max_attempts: int, window_seconds: int, enabled: bool = True) -> None:
        self._max = max_attempts
        self._window = float(window_seconds)
        self._enabled = enabled
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def _check_bucket(self, bucket: deque[float], now: float) -> int:
        cutoff = now - self._window
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= self._max:
            return max(1, math.ceil(bucket[0] + self._window - now))
        bucket.append(now)
        return 0

    def check(self, request: Request, email: str) -> None:
        """Record one credential attempt; raise 429 when over the limit."""
        if not self._enabled or not settings.auth_rate_limit_enabled:
            return
        client = request.client
        ip = client.host if client else "unknown"
        now = time.monotonic()
        retry_after = 0
        with self._lock:
            retry_after = max(
                self._check_bucket(self._hits[f"ip:{ip}"], now),
                self._check_bucket(self._hits[f"ip+email:{ip}:{email}"], now),
            )
        if retry_after:
            log.warning("auth_rate_limit_exceeded", ip=ip)
            raise HTTPException(
                status_code=429,
                detail=(f"Too many sign-in attempts. Try again in about {retry_after} seconds."),
                headers={"Retry-After": str(retry_after)},
            )


def get_auth_limiter(request: Request) -> AuthRateLimiter:
    limiter = getattr(request.app.state, "auth_limiter", None)
    if limiter is None:
        limiter = AuthRateLimiter(
            max_attempts=settings.auth_rate_limit_attempts,
            window_seconds=settings.auth_rate_limit_window_seconds,
        )
        request.app.state.auth_limiter = limiter
    return limiter  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Account operations shared by routes
# ---------------------------------------------------------------------------


def register_user(
    request: Request, email: str, password: str, *, email_verified: bool = True
) -> UserRecord:
    """Create a trial-tier user; generic 400 when the email is taken.

    ``email_verified`` defaults to True (grandfathering: every path
    that predates verification creates verified accounts). The
    registration route passes False only when the email provider is
    configured, so the new account must verify before login.
    """
    store = get_user_store(request)
    user = UserRecord(
        id=str(uuid.uuid4()),
        email=email,
        password_hash=hash_password(password),
        tier="trial",
        created_at=datetime.now(UTC).isoformat(),
        is_active=True,
        email_verified=email_verified,
    )
    if not store.create_user(user):
        # Deliberately generic: the message must not confirm that this
        # email is registered (user-enumeration hygiene).
        raise HTTPException(
            status_code=400, detail="Registration could not be completed with these details."
        )
    log.info("user_registered", user_id=user.id, tier=user.tier)
    return user


def authenticate_user(request: Request, email: str, password: str) -> UserRecord:
    """Verify credentials; one identical 401 for every failure mode."""
    user = get_user_store(request).get_user_by_email(email)
    if user is None:
        verify_password(password, _DUMMY_HASH)  # timing equalisation; result discarded
        raise HTTPException(status_code=401, detail="Invalid email or password.")
    if not user.is_active or not verify_password(password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid email or password.")
    return user


def generate_user_api_key(label: str) -> tuple[str, str, str]:
    """Mint a raw API key; returns (raw_key, key_hash, key_id).

    Same format and hash scheme as ``scripts/generate_api_key.py``, so
    user keys are indistinguishable from env keys downstream (quota,
    repo isolation) — only the hash is ever stored.
    """
    safe_label = "".join(ch for ch in label if ch.isalnum() or ch in "-_")[:24] or "user"
    raw_key = f"am_{safe_label}_{secrets.token_urlsafe(32)}"
    key_hash = hash_api_key(raw_key)
    return raw_key, key_hash, key_id_for_hash(key_hash)


__all__ = [
    "EMAIL_RE",
    "MAX_PASSWORD_LENGTH",
    "MIN_PASSWORD_LENGTH",
    "AuthRateLimiter",
    "CHALLENGE_TTL_MINUTES",
    "authenticate_user",
    "create_access_token",
    "create_totp_challenge",
    "decode_totp_challenge",
    "generate_user_api_key",
    "invalidate_sessions",
    "get_auth_limiter",
    "get_current_user",
    "get_user_store",
    "hash_password",
    "register_user",
    "validate_email",
    "validate_password",
    "verify_password",
]
