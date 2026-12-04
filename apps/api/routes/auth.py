"""Customer account endpoints: register, login, profile, API keys, usage.

Customers sign up with email + password and receive a short-lived JWT
(see ``apps.api.core.auth`` for the session design). With that JWT they
manage their own API keys: the raw key is returned **once**, at
creation; only its SHA-256 hash is stored, and from then on the key
works through the same middleware/quota/repo-isolation path as
env-configured keys. Every handler here is scoped to the authenticated
user — a user can never list, revoke, or read usage for another user.

Password reset is **admin-issued**: no email provider is configured, so
there is deliberately no "email me a link" flow. An admin mints a
one-time token via ``POST /v1/admin/password-reset-token`` and hands it
to the customer out-of-band; the customer completes the reset at
``POST /v1/auth/password-reset/confirm``. See docs/customer-accounts.md.
"""

from __future__ import annotations

from datetime import UTC, datetime

import structlog
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from apps.api.core import auth, persistence, quota
from apps.api.core.config import settings

router = APIRouter(prefix="/v1/auth", tags=["auth"])
log = structlog.get_logger(__name__)


# --- schemas ---------------------------------------------------------------


class Credentials(BaseModel):
    email: str = Field(..., min_length=3, max_length=320)
    password: str = Field(..., min_length=1, max_length=auth.MAX_PASSWORD_LENGTH)


class UserResponse(BaseModel):
    id: str
    email: str
    tier: str
    created_at: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in_minutes: int
    user: UserResponse


class ApiKeySummary(BaseModel):
    key_id: str
    label: str
    created_at: str
    revoked: bool


class ApiKeyListResponse(BaseModel):
    keys: list[ApiKeySummary]


class CreateKeyRequest(BaseModel):
    label: str = Field("", max_length=80)


class CreateKeyResponse(ApiKeySummary):
    api_key: str  # the raw key — returned ONCE, never stored or shown again


class UsageBucket(BaseModel):
    used: int
    limit: int | None


class KeyUsage(BaseModel):
    key_id: str
    label: str
    revoked: bool
    searches: UsageBucket
    generations: UsageBucket


class AccountUsageResponse(BaseModel):
    tier: str
    period: str
    searches: UsageBucket
    generations: UsageBucket
    keys: list[KeyUsage]


class ResetConfirmRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=320)
    token: str = Field(..., min_length=16, max_length=512)
    new_password: str = Field(..., min_length=1, max_length=auth.MAX_PASSWORD_LENGTH)


def _user_response(user: persistence.UserRecord) -> UserResponse:
    return UserResponse(id=user.id, email=user.email, tier=user.tier, created_at=user.created_at)


def _token_response(user: persistence.UserRecord) -> TokenResponse:
    return TokenResponse(
        access_token=auth.create_access_token(user),
        expires_in_minutes=settings.access_token_expire_minutes,
        user=_user_response(user),
    )


# --- register / login / session ----------------------------------------------


@router.post("/register", response_model=TokenResponse, status_code=201)
def register(request: Request, body: Credentials) -> TokenResponse:
    email = auth.validate_email(body.email)
    auth.get_auth_limiter(request).check(request, email)
    auth.validate_password(body.password)
    user = auth.register_user(request, email, body.password)
    return _token_response(user)


@router.post("/login", response_model=TokenResponse)
def login(request: Request, body: Credentials) -> TokenResponse:
    email = auth.validate_email(body.email)
    auth.get_auth_limiter(request).check(request, email)
    user = auth.authenticate_user(request, email, body.password)
    return _token_response(user)


@router.get("/me", response_model=UserResponse)
def me(request: Request) -> UserResponse:
    return _user_response(auth.get_current_user(request))


@router.post("/logout")
def logout(request: Request) -> dict[str, str]:
    auth.get_current_user(request)  # must hold a valid session to log out
    # Sessions are stateless JWTs: there is nothing server-side to
    # revoke. The client discards the token; it expires on its own
    # within ACCESS_TOKEN_EXPIRE_MINUTES. Documented, not hidden.
    return {"detail": "Logged out. Discard your access token; it expires shortly."}


# --- API key management --------------------------------------------------------


@router.get("/keys", response_model=ApiKeyListResponse)
def list_keys(request: Request) -> ApiKeyListResponse:
    user = auth.get_current_user(request)
    store = auth.get_user_store(request)
    return ApiKeyListResponse(
        keys=[
            ApiKeySummary(
                key_id=record.key_id,
                label=record.label,
                created_at=record.created_at,
                revoked=record.revoked,
            )
            for record in store.list_user_keys(user.id)
        ]
    )


@router.post("/keys", response_model=CreateKeyResponse, status_code=201)
def create_key(request: Request, body: CreateKeyRequest) -> CreateKeyResponse:
    user = auth.get_current_user(request)
    label = body.label.strip()
    raw_key, key_hash, key_id = auth.generate_user_api_key(label or user.email)
    record = persistence.UserKeyRecord(
        key_hash=key_hash,
        key_id=key_id,
        user_id=user.id,
        label=label,
        created_at=datetime.now(UTC).isoformat(),
        revoked_at=None,
    )
    auth.get_user_store(request).save_user_key(record)
    log.info("user_api_key_created", user_id=user.id, key_id=key_id)
    return CreateKeyResponse(
        key_id=key_id,
        label=label,
        created_at=record.created_at,
        revoked=False,
        api_key=raw_key,
    )


@router.delete("/keys/{key_id}")
def revoke_key(request: Request, key_id: str) -> dict[str, str]:
    user = auth.get_current_user(request)
    store = auth.get_user_store(request)
    # Scoped to the caller's own keys: another user's key id is a plain
    # 404, indistinguishable from a key that never existed.
    if not store.revoke_user_key(user.id, key_id):
        raise HTTPException(status_code=404, detail="API key not found.")
    log.info("user_api_key_revoked", user_id=user.id, key_id=key_id)
    return {"detail": "API key revoked."}


# --- account-level usage -------------------------------------------------------


@router.get("/usage", response_model=AccountUsageResponse)
def account_usage(request: Request) -> AccountUsageResponse:
    user = auth.get_current_user(request)
    store = auth.get_user_store(request)
    usage_store = quota.get_store(request)
    period = quota.current_period()
    searches_limit, generations_limit = quota.limits_for_tier(user.tier)

    keys: list[KeyUsage] = []
    total_searches = 0
    total_generations = 0
    for record in store.list_user_keys(user.id):
        usage = usage_store.get_usage(record.key_id, period)
        total_searches += usage["searches"]
        total_generations += usage["generations"]
        keys.append(
            KeyUsage(
                key_id=record.key_id,
                label=record.label,
                revoked=record.revoked,
                searches=UsageBucket(used=usage["searches"], limit=searches_limit),
                generations=UsageBucket(used=usage["generations"], limit=generations_limit),
            )
        )
    # Limits in the existing system are enforced per key; the totals
    # below are the sum of what the account's keys have used, and each
    # key's limit is the account tier's per-key allowance.
    return AccountUsageResponse(
        tier=user.tier,
        period=period,
        searches=UsageBucket(used=total_searches, limit=searches_limit),
        generations=UsageBucket(used=total_generations, limit=generations_limit),
        keys=keys,
    )


# --- password reset (admin-issued token) ---------------------------------------


@router.post("/password-reset/confirm")
def password_reset_confirm(request: Request, body: ResetConfirmRequest) -> dict[str, str]:
    email = auth.validate_email(body.email)
    auth.get_auth_limiter(request).check(request, email)
    auth.validate_password(body.new_password)
    store = auth.get_user_store(request)
    user_id = store.consume_reset_token(auth.hash_api_key(body.token))
    user = store.get_user_by_id(user_id) if user_id else None
    # One uniform failure: bad token, expired token, used token, and an
    # email that does not match the token's account are indistinguishable.
    if user is None or user.email != email or not user.is_active:
        raise HTTPException(status_code=400, detail="This reset token is invalid or has expired.")
    store.update_user_password(user.id, auth.hash_password(body.new_password))
    log.info("password_reset_completed", user_id=user.id)
    return {"detail": "Password updated. Sign in with your new password."}


__all__ = ["router"]
