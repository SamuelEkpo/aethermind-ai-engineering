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

import dataclasses
import shutil
from datetime import UTC, datetime
from pathlib import Path

import structlog
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from apps.api.core import auth, persistence, quota
from apps.api.core import totp as totp_core
from apps.api.core.config import settings
from apps.api.routes.billing import SubscriptionInfo, subscription_info_for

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
    # Trial lifecycle (audit M-1): set only for trial-tier accounts —
    # when the trial ends and whole days remaining. Paid tiers get null.
    trial_ends_at: str | None = None
    trial_days_remaining: int | None = None
    # Tracked Paddle subscription (audit R2): populated by /me (the
    # account-state read); null when the account has no tracked
    # subscription. Register/login responses leave it null — the
    # dashboard reads it from /me like it does the tier.
    subscription: SubscriptionInfo | None = None


class TokenResponse(BaseModel):
    # access_token/user are null exactly when requires_totp is true:
    # the password was right, a TOTP code is still owed, and
    # challenge_token (5 minutes, single-purpose) is the only credential.
    access_token: str | None = None
    token_type: str = "bearer"
    expires_in_minutes: int
    user: UserResponse | None = None
    requires_totp: bool = False
    challenge_token: str | None = None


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
    trial_ends_at: str | None = None
    trial_days_remaining: int | None = None


class ResetConfirmRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=320)
    token: str = Field(..., min_length=16, max_length=512)
    new_password: str = Field(..., min_length=1, max_length=auth.MAX_PASSWORD_LENGTH)


def _user_response(user: persistence.UserRecord) -> UserResponse:
    trial_ends_at, trial_days_remaining = quota.trial_status_for_user(user)
    return UserResponse(
        id=user.id,
        email=user.email,
        tier=user.tier,
        created_at=user.created_at,
        trial_ends_at=trial_ends_at,
        trial_days_remaining=trial_days_remaining,
    )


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
    record = auth.get_user_store(request).get_totp(user.id)
    if record is not None and record.enabled:
        return TokenResponse(
            expires_in_minutes=auth.CHALLENGE_TTL_MINUTES,
            requires_totp=True,
            challenge_token=auth.create_totp_challenge(user),
        )
    return _token_response(user)


class TotpLoginRequest(BaseModel):
    challenge_token: str = Field(..., min_length=16, max_length=4096)
    code: str = Field(..., min_length=6, max_length=64)


@router.post("/login/totp", response_model=TokenResponse)
def login_totp(request: Request, body: TotpLoginRequest) -> TokenResponse:
    """Second step of login for accounts with TOTP 2FA enabled.

    Accepts the 6-digit authenticator code (with replay protection) or
    a single-use recovery code. Failures are uniform and rate-limited
    by the same credential limiter as password login.
    """
    user_id = auth.decode_totp_challenge(body.challenge_token)
    store = auth.get_user_store(request)
    user = store.get_user_by_id(user_id)
    if user is None or not user.is_active:
        raise HTTPException(status_code=401, detail="Invalid or expired code.")
    auth.get_auth_limiter(request).check(request, user.email)
    record = store.get_totp(user.id)
    if record is None or not record.enabled:
        raise HTTPException(status_code=401, detail="Invalid or expired code.")

    matched_step = totp_core.verify_code(record.secret, body.code, record.last_step)
    if matched_step is not None:
        store.save_totp(dataclasses.replace(record, last_step=matched_step))
        log.info("totp_login_succeeded", user_id=user.id)
        return _token_response(user)

    matched_hash = totp_core.match_recovery_code(body.code, record.recovery_hashes)
    if matched_hash is not None:
        remaining = tuple(h for h in record.recovery_hashes if h != matched_hash)
        store.save_totp(dataclasses.replace(record, recovery_hashes=remaining))
        log.warning("totp_recovery_code_used", user_id=user.id, remaining=len(remaining))
        return _token_response(user)

    raise HTTPException(status_code=401, detail="Invalid or expired code.")


@router.get("/me", response_model=UserResponse)
def me(request: Request) -> UserResponse:
    user = auth.get_current_user(request)
    # The subscription read runs the lapsed-cancellation backstop
    # (audit R2c), which can change the tier — build the response
    # from a fresh read afterwards so both fields agree.
    subscription = subscription_info_for(request, user)
    fresh = auth.get_user_store(request).get_user_by_id(user.id)
    response = _user_response(fresh if fresh is not None else user)
    return response.model_copy(update={"subscription": subscription})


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
    # Per-tier active-key cap (pricing promise, audit H-2). Revoked keys
    # do not count; existing keys are never touched by the enforcement.
    store = auth.get_user_store(request)
    active_keys = sum(1 for record in store.list_user_keys(user.id) if not record.revoked)
    quota.enforce_api_key_limit(user.tier, active_keys)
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
    trial_ends_at, trial_days_remaining = quota.trial_status_for_user(user)
    return AccountUsageResponse(
        tier=user.tier,
        period=period,
        searches=UsageBucket(used=total_searches, limit=searches_limit),
        generations=UsageBucket(used=total_generations, limit=generations_limit),
        keys=keys,
        trial_ends_at=trial_ends_at,
        trial_days_remaining=trial_days_remaining,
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


# --- account settings: password, sessions, 2FA, deletion ----------------------


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=auth.MAX_PASSWORD_LENGTH)
    new_password: str = Field(..., min_length=1, max_length=auth.MAX_PASSWORD_LENGTH)


@router.post("/change-password", response_model=TokenResponse)
def change_password(request: Request, body: ChangePasswordRequest) -> TokenResponse:
    """Change password; every OTHER session is invalidated.

    The response carries a fresh session token so the current device
    stays signed in while all previously issued tokens die.
    """
    user = auth.get_current_user(request)
    auth.get_auth_limiter(request).check(request, user.email)
    if not auth.verify_password(body.current_password, user.password_hash):
        raise HTTPException(status_code=401, detail="Current password is incorrect.")
    auth.validate_password(body.new_password)
    store = auth.get_user_store(request)
    store.update_user_password(user.id, auth.hash_password(body.new_password))
    auth.invalidate_sessions(request, user.id)
    log.info("password_changed", user_id=user.id)
    return _token_response(user)


@router.post("/logout-all")
def logout_all(request: Request) -> dict[str, str]:
    """Invalidate every session for this account, including this one."""
    user = auth.get_current_user(request)
    auth.invalidate_sessions(request, user.id)
    log.info("logout_all", user_id=user.id)
    return {"detail": "All sessions signed out. Sign in again to continue."}


class TotpSetupResponse(BaseModel):
    secret: str
    otpauth_uri: str


class TotpConfirmRequest(BaseModel):
    code: str = Field(..., min_length=6, max_length=64)


class TotpConfirmResponse(BaseModel):
    recovery_codes: list[str]  # shown ONCE; only hashes are stored


class TotpStatusResponse(BaseModel):
    enabled: bool


@router.get("/2fa", response_model=TotpStatusResponse)
def totp_status(request: Request) -> TotpStatusResponse:
    user = auth.get_current_user(request)
    record = auth.get_user_store(request).get_totp(user.id)
    return TotpStatusResponse(enabled=bool(record and record.enabled))


@router.post("/2fa/setup", response_model=TotpSetupResponse)
def totp_setup(request: Request) -> TotpSetupResponse:
    """Start (or restart) enrolment: a fresh secret, not yet active."""
    user = auth.get_current_user(request)
    store = auth.get_user_store(request)
    existing = store.get_totp(user.id)
    if existing is not None and existing.enabled:
        raise HTTPException(
            status_code=400,
            detail="Two-factor authentication is already enabled. Disable it first to re-enrol.",
        )
    secret = totp_core.generate_secret()
    store.save_totp(
        persistence.TotpRecord(
            user_id=user.id,
            secret=secret,
            enabled=False,
            last_step=-1,
            recovery_hashes=(),
            created_at=datetime.now(UTC).isoformat(),
        )
    )
    return TotpSetupResponse(secret=secret, otpauth_uri=totp_core.otpauth_uri(secret, user.email))


@router.post("/2fa/confirm", response_model=TotpConfirmResponse)
def totp_confirm(request: Request, body: TotpConfirmRequest) -> TotpConfirmResponse:
    """Activate 2FA after proving the authenticator produces valid codes."""
    user = auth.get_current_user(request)
    auth.get_auth_limiter(request).check(request, user.email)
    store = auth.get_user_store(request)
    record = store.get_totp(user.id)
    if record is None or record.enabled:
        raise HTTPException(status_code=400, detail="No pending two-factor setup for this account.")
    matched = totp_core.verify_code(record.secret, body.code, record.last_step)
    if matched is None:
        raise HTTPException(status_code=401, detail="That code did not match. Try again.")
    codes = totp_core.generate_recovery_codes()
    store.save_totp(
        dataclasses.replace(
            record,
            enabled=True,
            last_step=matched,
            recovery_hashes=tuple(totp_core.hash_recovery_code(c) for c in codes),
        )
    )
    log.info("totp_enabled", user_id=user.id)
    return TotpConfirmResponse(recovery_codes=codes)


class TotpDisableRequest(BaseModel):
    password: str = Field(..., min_length=1, max_length=auth.MAX_PASSWORD_LENGTH)
    code: str = Field(..., min_length=6, max_length=64)


@router.post("/2fa/disable")
def totp_disable(request: Request, body: TotpDisableRequest) -> dict[str, str]:
    """Disable 2FA — requires the password AND a current code/recovery code."""
    user = auth.get_current_user(request)
    auth.get_auth_limiter(request).check(request, user.email)
    store = auth.get_user_store(request)
    record = store.get_totp(user.id)
    if record is None or not record.enabled:
        raise HTTPException(status_code=400, detail="Two-factor authentication is not enabled.")
    password_ok = auth.verify_password(body.password, user.password_hash)
    code_ok = (
        totp_core.verify_code(record.secret, body.code, record.last_step) is not None
        or totp_core.match_recovery_code(body.code, record.recovery_hashes) is not None
    )
    if not (password_ok and code_ok):
        raise HTTPException(status_code=401, detail="Password and code could not be verified.")
    store.delete_totp(user.id)
    log.warning("totp_disabled", user_id=user.id)
    return {"detail": "Two-factor authentication disabled."}


class DeleteAccountRequest(BaseModel):
    password: str = Field(..., min_length=1, max_length=auth.MAX_PASSWORD_LENGTH)


@router.delete("/me")
def delete_account(request: Request, body: DeleteAccountRequest) -> dict[str, str]:
    """Permanently delete the account and its data (password-confirmed).

    Removes: the user, their API keys, social identities, 2FA, reset
    tokens and session state, plus every key's persisted repos, usage
    counters, runtime registry entries and on-disk workspaces. This
    cannot be undone. Social-only accounts (no known password) delete
    via support instead — see docs/customer-accounts.md.
    """
    user = auth.get_current_user(request)
    auth.get_auth_limiter(request).check(request, user.email)
    if not auth.verify_password(body.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Password is incorrect.")
    store = auth.get_user_store(request)
    usage_store = quota.get_store(request)
    runtime_repos = getattr(request.app.state, "customer_repos", None)
    for record in store.list_user_keys(user.id):
        usage_store.delete_customer_data(record.key_id)
        if isinstance(runtime_repos, dict):
            runtime_repos.pop(record.key_id, None)
        workspace = Path(settings.customer_workspace_root) / record.key_id
        shutil.rmtree(workspace, ignore_errors=True)
    store.delete_user(user.id)
    log.warning("account_deleted", user_id=user.id)
    return {"detail": "Account deleted."}


__all__ = ["router"]
