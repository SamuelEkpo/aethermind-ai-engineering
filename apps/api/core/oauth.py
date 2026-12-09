"""Social login: OAuth 2.0 / OIDC authorization-code flow.

Providers: Google (OIDC), GitHub (OAuth 2.0), Apple (OIDC with a
form_post callback and an ES256 client-secret JWT). A provider is part
of the product surface **only when fully configured** via env vars —
``settings.oauth_enabled_providers`` is the single source of truth,
``GET /v1/auth/providers`` exposes it, and the login page renders
buttons strictly from that list. No credentials, no button.

Flow: the browser hits ``GET /v1/auth/oauth/{provider}/start`` and is
redirected to the provider with a signed, short-lived ``state`` (CSRF
protection, PyJWT — the same secret as sessions). The provider returns
to the registered callback; the API exchanges the code, reads the
profile, and resolves the account:

1. an existing (provider, subject) identity wins — Apple only sends
   the email on the *first* authorization, so identity-first is
   required, not optional;
2. otherwise a **verified** provider email links to the existing
   account with that email;
3. otherwise a new trial account is created (random unusable password
   hash — the user signs in socially, and can set a password later via
   the support-issued reset flow) and the identity is linked.

Unverified provider email never creates or links an account. On
success the browser is redirected to the site dashboard with the
session JWT in the URL *fragment* (fragments are not sent to servers
or written to server logs); the dashboard stores it and scrubs the
fragment immediately. Errors redirect to the login page with a generic
error code — provider details stay in the server logs.

Credentials come only from env vars (see docs/oauth-setup.md). This
module never sees a credential that was not configured by Samuel.
"""

from __future__ import annotations

import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

import httpx
import jwt
import structlog
from fastapi import Request

from apps.api.core import auth
from apps.api.core.config import settings
from apps.api.core.persistence import UserRecord

log = structlog.get_logger(__name__)

_HTTP_TIMEOUT_S = 15.0
_STATE_TYPE = "oauth_state"
_STATE_TTL_MINUTES = 10


class OAuthError(Exception):
    """A flow failure carrying a generic, user-safe error code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Provider:
    name: str
    authorize_url: str
    token_url: str
    scopes: str


PROVIDERS: dict[str, Provider] = {
    "google": Provider(
        name="google",
        authorize_url="https://accounts.google.com/o/oauth2/v2/auth",
        token_url="https://oauth2.googleapis.com/token",
        scopes="openid email profile",
    ),
    "github": Provider(
        name="github",
        authorize_url="https://github.com/login/oauth/authorize",
        token_url="https://github.com/login/oauth/access_token",
        scopes="read:user user:email",
    ),
    "apple": Provider(
        name="apple",
        authorize_url="https://appleid.apple.com/auth/authorize",
        token_url="https://appleid.apple.com/auth/token",
        scopes="name email",
    ),
}

_GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
_GITHUB_USER_URL = "https://api.github.com/user"
_GITHUB_EMAILS_URL = "https://api.github.com/user/emails"
_APPLE_ISSUER = "https://appleid.apple.com"
_APPLE_JWKS_URL = "https://appleid.apple.com/auth/keys"


@dataclass(frozen=True)
class Profile:
    subject: str
    email: str | None
    email_verified: bool


def redirect_uri(provider: str) -> str:
    """The callback URI registered in each provider console (exact match)."""
    return f"{settings.api_public_base_url.rstrip('/')}/v1/auth/oauth/{provider}/callback"


def is_enabled(provider: str) -> bool:
    return provider in settings.oauth_enabled_providers


# ---------------------------------------------------------------------------
# State (CSRF) tokens
# ---------------------------------------------------------------------------


def make_state(provider: str, nonce: str) -> str:
    now = datetime.now(UTC)
    payload = {
        "type": _STATE_TYPE,
        "provider": provider,
        "nonce": nonce,
        "iat": now,
        "exp": now + timedelta(minutes=_STATE_TTL_MINUTES),
    }
    return jwt.encode(payload, settings.secret_key, algorithm="HS256")


def parse_state(token: str, provider: str) -> str:
    """Validate a state token for this provider; return its nonce."""
    try:
        payload = jwt.decode(token, settings.secret_key, algorithms=["HS256"])
    except jwt.PyJWTError as exc:
        raise OAuthError("state") from exc
    if payload.get("type") != _STATE_TYPE or payload.get("provider") != provider:
        raise OAuthError("state")
    nonce = payload.get("nonce")
    if not isinstance(nonce, str) or not nonce:
        raise OAuthError("state")
    return nonce


# ---------------------------------------------------------------------------
# Authorize URLs
# ---------------------------------------------------------------------------


def build_authorize_url(provider: str, state: str, nonce: str) -> str:
    spec = PROVIDERS[provider]
    params: dict[str, str] = {
        "client_id": _client_id(provider),
        "redirect_uri": redirect_uri(provider),
        "response_type": "code",
        "scope": spec.scopes,
        "state": state,
    }
    if provider == "google":
        params["nonce"] = nonce
        params["access_type"] = "online"
        params["prompt"] = "select_account"
    elif provider == "apple":
        # Apple requires form_post for any flow requesting email/name.
        params["response_mode"] = "form_post"
    return f"{spec.authorize_url}?{urlencode(params)}"


def _client_id(provider: str) -> str:
    return {
        "google": settings.google_client_id,
        "github": settings.github_client_id,
        "apple": settings.apple_client_id,
    }[provider]


def _client_secret(provider: str) -> str:
    if provider == "apple":
        return _apple_client_secret()
    return {
        "google": settings.google_client_secret,
        "github": settings.github_client_secret,
    }[provider]


def _apple_client_secret() -> str:
    """Apple's client secret is a short-lived ES256 JWT signed with the .p8 key."""
    now = datetime.now(UTC)
    payload = {
        "iss": settings.apple_team_id,
        "iat": now,
        "exp": now + timedelta(days=30),
        "aud": _APPLE_ISSUER,
        "sub": settings.apple_client_id,
    }
    return jwt.encode(
        payload,
        settings.apple_private_key.replace("\\n", "\n"),
        algorithm="ES256",
        headers={"kid": settings.apple_key_id},
    )


# ---------------------------------------------------------------------------
# Code exchange + profile (the network seam — tests substitute these)
# ---------------------------------------------------------------------------


def exchange_code(provider: str, code: str) -> dict[str, object]:
    spec = PROVIDERS[provider]
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri(provider),
        "client_id": _client_id(provider),
        "client_secret": _client_secret(provider),
    }
    try:
        with httpx.Client(timeout=_HTTP_TIMEOUT_S) as client:
            response = client.post(
                spec.token_url,
                data=data,
                headers={"Accept": "application/json"},
            )
    except httpx.HTTPError as exc:
        log.warning("oauth_exchange_transport_failed", provider=provider, error=repr(exc))
        raise OAuthError("exchange") from exc
    if response.status_code != 200:
        log.warning("oauth_exchange_rejected", provider=provider, status=response.status_code)
        raise OAuthError("exchange")
    tokens = response.json()
    if not isinstance(tokens, dict) or ("access_token" not in tokens and "id_token" not in tokens):
        raise OAuthError("exchange")
    return tokens


def _get_json(url: str, access_token: str) -> dict[str, object]:
    try:
        with httpx.Client(timeout=_HTTP_TIMEOUT_S) as client:
            response = client.get(
                url,
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Accept": "application/json",
                },
            )
    except httpx.HTTPError as exc:
        raise OAuthError("profile") from exc
    if response.status_code != 200:
        raise OAuthError("profile")
    data = response.json()
    if not isinstance(data, dict):
        raise OAuthError("profile")
    return data


def _get_json_list(url: str, access_token: str) -> list[dict[str, object]]:
    try:
        with httpx.Client(timeout=_HTTP_TIMEOUT_S) as client:
            response = client.get(
                url,
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Accept": "application/json",
                },
            )
    except httpx.HTTPError as exc:
        raise OAuthError("profile") from exc
    if response.status_code != 200:
        raise OAuthError("profile")
    data = response.json()
    if not isinstance(data, list):
        raise OAuthError("profile")
    return [item for item in data if isinstance(item, dict)]


def fetch_profile(provider: str, tokens: dict[str, object]) -> Profile:
    if provider == "apple":
        id_token = tokens.get("id_token")
        if not isinstance(id_token, str):
            raise OAuthError("profile")
        return _profile_from_apple_id_token(id_token)

    access_token = tokens.get("access_token")
    if not isinstance(access_token, str):
        raise OAuthError("exchange")

    if provider == "google":
        info = _get_json(_GOOGLE_USERINFO_URL, access_token)
        subject = info.get("sub")
        email = info.get("email")
        if not isinstance(subject, str) or not subject:
            raise OAuthError("profile")
        return Profile(
            subject=subject,
            email=email.lower() if isinstance(email, str) else None,
            email_verified=info.get("email_verified") is True,
        )

    if provider == "github":
        user = _get_json(_GITHUB_USER_URL, access_token)
        subject_id = user.get("id")
        if not isinstance(subject_id, int):
            raise OAuthError("profile")
        # The authoritative email is the primary *verified* address from
        # the emails endpoint — the public profile email is not proof.
        for entry in _get_json_list(_GITHUB_EMAILS_URL, access_token):
            if entry.get("primary") is True and entry.get("verified") is True:
                email = entry.get("email")
                if isinstance(email, str) and email:
                    return Profile(
                        subject=str(subject_id), email=email.lower(), email_verified=True
                    )
        return Profile(subject=str(subject_id), email=None, email_verified=False)

    raise OAuthError("provider")


_apple_jwks_client: jwt.PyJWKClient | None = None


def _verify_apple_id_token(id_token: str) -> dict[str, object]:
    global _apple_jwks_client
    if _apple_jwks_client is None:
        _apple_jwks_client = jwt.PyJWKClient(_APPLE_JWKS_URL)
    try:
        signing_key = _apple_jwks_client.get_signing_key_from_jwt(id_token)
        claims = jwt.decode(
            id_token,
            signing_key.key,
            algorithms=["RS256"],
            audience=settings.apple_client_id,
            issuer=_APPLE_ISSUER,
        )
    except jwt.PyJWTError as exc:
        raise OAuthError("profile") from exc
    return claims


def _profile_from_apple_id_token(id_token: str) -> Profile:
    claims = _verify_apple_id_token(id_token)
    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject:
        raise OAuthError("profile")
    email = claims.get("email")
    verified_raw = claims.get("email_verified")
    return Profile(
        subject=subject,
        email=email.lower() if isinstance(email, str) and email else None,
        email_verified=verified_raw is True or verified_raw == "true",
    )


# ---------------------------------------------------------------------------
# Account resolution
# ---------------------------------------------------------------------------


def find_or_create_user(request: Request, provider: str, profile: Profile) -> UserRecord:
    """Resolve a provider profile to a local account (see module docstring)."""
    store = auth.get_user_store(request)

    linked_user_id = store.get_identity_user_id(provider, profile.subject)
    if linked_user_id is not None:
        user = store.get_user_by_id(linked_user_id)
        if user is not None and user.is_active:
            return user
        raise OAuthError("account")

    if profile.email is None or not profile.email_verified:
        raise OAuthError("unverified_email")
    email = profile.email.strip().lower()

    existing = store.get_user_by_email(email)
    if existing is not None:
        if not existing.is_active:
            raise OAuthError("account")
        store.save_identity(provider, profile.subject, existing.id, email)
        # The provider has verified this email (checked above), so an
        # OAuth sign-in verifies the local account too — OAuth users
        # are never held at the email-verification login gate.
        if not existing.email_verified:
            store.set_email_verified(existing.id)
            existing = store.get_user_by_id(existing.id) or existing
        log.info("oauth_identity_linked", provider=provider, user_id=existing.id)
        return existing

    user = UserRecord(
        id=str(uuid.uuid4()),
        email=email,
        # Social-only account: the password is a random secret nobody
        # knows. The user can set a real password later through the
        # support-issued reset flow (docs/customer-accounts.md).
        password_hash=auth.hash_password(secrets.token_urlsafe(32)),
        tier="trial",
        created_at=datetime.now(UTC).isoformat(),
        is_active=True,
        # The provider verified this email before we got here.
        email_verified=True,
    )
    if not store.create_user(user):
        # Lost a race with a concurrent first sign-in for this email.
        winner = store.get_user_by_email(email)
        if winner is None:
            raise OAuthError("account")
        store.save_identity(provider, profile.subject, winner.id, email)
        return winner
    store.save_identity(provider, profile.subject, user.id, email)
    log.info("user_registered_via_oauth", provider=provider, user_id=user.id)
    return user


__all__ = [
    "PROVIDERS",
    "OAuthError",
    "Profile",
    "build_authorize_url",
    "exchange_code",
    "fetch_profile",
    "find_or_create_user",
    "is_enabled",
    "make_state",
    "parse_state",
    "redirect_uri",
]
