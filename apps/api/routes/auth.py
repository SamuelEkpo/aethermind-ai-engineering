"""Customer account endpoints: register, login, profile, API keys, usage.

Customers sign up with email + password and receive a short-lived JWT
(see ``apps.api.core.auth`` for the session design). With that JWT they
manage their own API keys: the raw key is returned **once**, at
creation; only its SHA-256 hash is stored, and from then on the key
works through the same middleware/quota/repo-isolation path as
env-configured keys. Every handler here is scoped to the authenticated
user — a user can never list, revoke, or read usage for another user.

Email verification + password recovery (v1 launch batch): when the
email provider is configured (``BREVO_API_KEY`` + ``BREVO_SENDER``,
see ``apps.api.core.email``), new registrations start unverified and
must confirm their email before login (403 ``email_not_verified`` —
deliberately not a 401, so the client never treats the gate as a dead
session); pre-existing accounts are grandfathered verified by the
schema default. Password recovery is self-service over the same
transport (``POST /v1/auth/password-reset/request`` → emailed link →
``POST /v1/auth/password-reset/confirm``); the admin-issued token
flow (``POST /v1/admin/password-reset-token``) remains as the
support fallback. With no provider configured, registration and
login behave exactly as before and no email is ever claimed sent.
"""

from __future__ import annotations

import dataclasses
import secrets
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import structlog
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from apps.api.core import auth, persistence, quota
from apps.api.core import email as email_core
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
    email_verified: bool = True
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
    # True exactly when registration created an UNVERIFIED account
    # (provider configured): no session is issued; the client must
    # tell the user to verify their email before signing in.
    email_verification_required: bool = False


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
        email_verified=user.email_verified,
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

# Verification tokens live 24 hours; reset tokens reuse the existing
# ``password_reset_token_expire_minutes`` setting (60 minutes).
VERIFICATION_TOKEN_TTL_HOURS = 24


def _issue_verification_email(request: Request, user: persistence.UserRecord) -> bool:
    """Mint a fresh verification token (invalidating prior ones) and email it.

    Returns the transport's honest sent flag. Only the token's SHA-256
    hash is stored; the raw token travels only in the emailed link.
    """
    store = auth.get_user_store(request)
    store.delete_verification_tokens_for_user(user.id)
    raw_token = secrets.token_urlsafe(32)
    expires_at = datetime.now(UTC) + timedelta(hours=VERIFICATION_TOKEN_TTL_HOURS)
    store.save_verification_token(auth.hash_api_key(raw_token), user.id, expires_at.isoformat())
    link = f"{settings.site_public_base_url}/verify.html?token={raw_token}&email={user.email}"
    result = email_core.send_email(
        user.email,
        "Verify your AetherMind email",
        (
            "<p>Welcome to AetherMind. Confirm this email address to activate "
            f'your account: <a href="{link}">Verify my email</a></p>'
            f"<p>The link expires in {VERIFICATION_TOKEN_TTL_HOURS} hours and "
            "can be used once. If you did not create this account, ignore "
            "this email.</p>"
        ),
        (
            "Welcome to AetherMind. Confirm this email address to activate "
            f"your account: {link}\nThe link expires in "
            f"{VERIFICATION_TOKEN_TTL_HOURS} hours and can be used once. "
            "If you did not create this account, ignore this email."
        ),
    )
    log.info(
        "verification_email_dispatched", user_id=user.id, sent=result.sent, reason=result.reason
    )
    return result.sent


def _email_not_verified_error() -> HTTPException:
    """The login gate: 403 (NOT 401) with a machine-readable code.

    A 401 from /v1/auth/* is what the site treats as a dead session
    and clears; the gate must never wipe a session, so it is a 403
    carrying ``detail.code == "email_not_verified"``.
    """
    return HTTPException(
        status_code=403,
        detail={
            "code": "email_not_verified",
            "message": "Verify your email address before signing in. "
            "Use the resend option if you need a fresh link.",
        },
    )


@router.post("/register", response_model=TokenResponse, status_code=201)
def register(request: Request, body: Credentials) -> TokenResponse:
    email = auth.validate_email(body.email)
    auth.get_auth_limiter(request).check(request, email)
    auth.validate_password(body.password)
    if email_core.provider_configured():
        # Provider ON: the account starts unverified, gets no session,
        # and must confirm the emailed link before it can log in.
        user = auth.register_user(request, email, body.password, email_verified=False)
        _issue_verification_email(request, user)
        return TokenResponse(
            expires_in_minutes=settings.access_token_expire_minutes,
            user=_user_response(user),
            email_verification_required=True,
        )
    user = auth.register_user(request, email, body.password)
    return _token_response(user)


@router.post("/login", response_model=TokenResponse)
def login(request: Request, body: Credentials) -> TokenResponse:
    email = auth.validate_email(body.email)
    auth.get_auth_limiter(request).check(request, email)
    user = auth.authenticate_user(request, email, body.password)
    if email_core.provider_configured() and not user.email_verified:
        raise _email_not_verified_error()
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


class VerifyEmailRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=320)
    token: str = Field(..., min_length=16, max_length=512)


class EmailOnlyRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=320)


@router.post("/verify-email")
def verify_email(request: Request, body: VerifyEmailRequest) -> dict[str, str]:
    """Consume a verification token and mark the account verified.

    One uniform failure for a bad, expired, used or mismatched token.
    """
    email = auth.validate_email(body.email)
    auth.get_auth_limiter(request).check(request, email)
    store = auth.get_user_store(request)
    # Peek first: a token submitted with the wrong email must fail
    # WITHOUT burning the real owner's token.
    token_hash = auth.hash_api_key(body.token)
    user_id = store.peek_verification_token(token_hash)
    user = store.get_user_by_id(user_id) if user_id else None
    if user is None or user.email != email or not user.is_active:
        raise HTTPException(
            status_code=400,
            detail="This verification link is invalid or has expired. Request a fresh one.",
        )
    if store.consume_verification_token(token_hash) is None:
        raise HTTPException(
            status_code=400,
            detail="This verification link is invalid or has expired. Request a fresh one.",
        )
    store.set_email_verified(user.id)
    log.info("email_verified", user_id=user.id)
    return {"detail": "Email verified. You can sign in now."}


@router.post("/verify-email/resend")
def resend_verification(request: Request, body: EmailOnlyRequest) -> dict[str, str]:
    """Resend a verification email — anti-enumeration-safe.

    The response is identical whether the email is unknown, already
    verified, or unverified; only an existing unverified account with
    a configured provider triggers a (fresh-token) send.
    """
    email = auth.validate_email(body.email)
    auth.get_auth_limiter(request).check(request, email)
    store = auth.get_user_store(request)
    user = store.get_user_by_email(email)
    if user is not None and user.is_active and not user.email_verified:
        _issue_verification_email(request, user)
    return {
        "detail": "If that account still needs verification, a fresh verification "
        "email is on its way."
    }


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


# --- password reset (emailed link; admin-issued token as fallback) -------------

_GENERIC_RESET_RESPONSE = {
    "detail": "If an account exists for that email, a password reset link "
    "has been sent. The link expires shortly and can be used once."
}


@router.post("/password-reset/request")
def password_reset_request(request: Request, body: EmailOnlyRequest) -> dict[str, str]:
    """Start self-service recovery — anti-enumeration-safe.

    The response shape is IDENTICAL whether or not the account
    exists. For an existing account a fresh single-use token (prior
    ones invalidated, hash-only storage, existing substrate) is
    emailed via the Brevo transport; the dispatch outcome is logged
    honestly (``sent=False, reason=no_provider`` when no provider is
    configured — the response still never claims an email was sent
    to this caller either way).
    """
    email = auth.validate_email(body.email)
    auth.get_auth_limiter(request).check(request, email)
    store = auth.get_user_store(request)
    user = store.get_user_by_email(email)
    if user is not None and user.is_active:
        store.delete_reset_tokens_for_user(user.id)
        raw_token = secrets.token_urlsafe(32)
        expires_at = datetime.now(UTC) + timedelta(
            minutes=settings.password_reset_token_expire_minutes
        )
        store.save_reset_token(auth.hash_api_key(raw_token), user.id, expires_at.isoformat())
        link = (
            f"{settings.site_public_base_url}/reset-password.html"
            f"?token={raw_token}&email={user.email}"
        )
        result = email_core.send_email(
            user.email,
            "Reset your AetherMind password",
            (
                "<p>We received a request to reset your AetherMind password: "
                f'<a href="{link}">Choose a new password</a></p>'
                "<p>The link expires in "
                f"{settings.password_reset_token_expire_minutes} minutes and "
                "can be used once. If you did not request this, ignore this "
                "email — your password is unchanged.</p>"
            ),
            (
                "We received a request to reset your AetherMind password: "
                f"{link}\nThe link expires in "
                f"{settings.password_reset_token_expire_minutes} minutes and "
                "can be used once. If you did not request this, ignore this "
                "email — your password is unchanged."
            ),
        )
        log.info(
            "password_reset_email_dispatched",
            user_id=user.id,
            sent=result.sent,
            reason=result.reason,
        )
    return dict(_GENERIC_RESET_RESPONSE)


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
    # Recovery kills every existing session (the codebase's cutoff
    # mechanism): a reset is exactly the moment a possibly-compromised
    # account must shed all prior tokens. User API keys are separate,
    # individually revocable credentials and — consistent with
    # change-password — are not touched here.
    auth.invalidate_sessions(request, user.id)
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
    if auth.verify_password(body.new_password, user.password_hash):
        raise HTTPException(
            status_code=400, detail="Your new password must be different from your current one."
        )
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
