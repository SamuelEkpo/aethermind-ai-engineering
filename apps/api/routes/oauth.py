"""Social-login routes: provider discovery, start, and callbacks.

``GET /v1/auth/providers`` is public and lists ONLY the providers
Samuel has actually configured — the login page renders its buttons
from this response, so an unconfigured provider never shows a dead
button (see docs/oauth-setup.md).

Callbacks: GET for Google/GitHub, form POST for Apple (form_post).
Success redirects to the site dashboard with the session JWT in the
URL fragment; failure redirects to the login page with a generic
``oauth_error`` code. Provider errors are logged, never surfaced.

Login-CSRF binding (audit M-5): ``/start`` also sets a short-lived
httpOnly cookie holding the same nonce that is signed into the state
token, and the callback requires the two to match — so a state token
minted in one browser cannot complete a sign-in in another. Apple's
form_post callback arrives as a cross-site POST, so its cookie uses
``SameSite=None`` (with ``Secure`` in production, as browsers require
for ``None``); the GET providers use ``SameSite=Lax``, which still
covers top-level navigation redirects.
"""

from __future__ import annotations

import hmac
import secrets
from typing import Annotated

import structlog
from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from apps.api.core import auth, oauth
from apps.api.core.config import settings

log = structlog.get_logger(__name__)

router = APIRouter(prefix="/v1/auth", tags=["auth"])


class ProvidersResponse(BaseModel):
    providers: list[str]


@router.get("/providers", response_model=ProvidersResponse)
def list_providers() -> ProvidersResponse:
    return ProvidersResponse(providers=settings.oauth_enabled_providers)


def _site_url(path: str) -> str:
    return f"{settings.site_public_base_url.rstrip('/')}{path}"


def _fail(code: str, provider: str) -> RedirectResponse:
    log.info("oauth_sign_in_failed", provider=provider, code=code)
    return RedirectResponse(url=_site_url(f"/login.html#oauth_error={code}"), status_code=302)


def _require_enabled(provider: str) -> None:
    if provider not in oauth.PROVIDERS:
        raise HTTPException(status_code=404, detail="Unknown sign-in provider.")
    if not oauth.is_enabled(provider):
        raise HTTPException(
            status_code=503,
            detail="This sign-in provider is not configured on this server.",
        )


_STATE_COOKIE = "am_oauth_state"
_STATE_COOKIE_PATH = "/v1/auth/oauth"
_STATE_COOKIE_MAX_AGE = 600  # matches the state token's 10-minute TTL


@router.get("/oauth/{provider}/start")
def oauth_start(provider: str) -> RedirectResponse:
    _require_enabled(provider)
    nonce = secrets.token_urlsafe(24)
    state = oauth.make_state(provider, nonce)
    response = RedirectResponse(
        url=oauth.build_authorize_url(provider, state, nonce), status_code=302
    )
    response.set_cookie(
        _STATE_COOKIE,
        nonce,
        max_age=_STATE_COOKIE_MAX_AGE,
        path=_STATE_COOKIE_PATH,
        httponly=True,
        secure=settings.is_production,
        samesite="none" if provider == "apple" else "lax",
    )
    return response


def _finish(request: Request, provider: str, code: str, state: str) -> RedirectResponse:
    try:
        nonce = oauth.parse_state(state, provider)
        # Cookie binding (audit M-5): the browser completing the flow
        # must be the browser that started it.
        cookie_nonce = request.cookies.get(_STATE_COOKIE, "")
        if not cookie_nonce or not hmac.compare_digest(cookie_nonce, nonce):
            raise oauth.OAuthError("state")
        tokens = oauth.exchange_code(provider, code)
        profile = oauth.fetch_profile(provider, tokens)
        user = oauth.find_or_create_user(request, provider, profile)
    except oauth.OAuthError as exc:
        return _fail(exc.code, provider)
    token = auth.create_access_token(user)
    # Fragment delivery: never in a server log or Referer header.
    response = RedirectResponse(url=_site_url(f"/dashboard.html#am_token={token}"), status_code=302)
    response.delete_cookie(_STATE_COOKIE, path=_STATE_COOKIE_PATH)
    return response


@router.get("/oauth/{provider}/callback")
def oauth_callback_get(
    provider: str, request: Request, code: str = "", state: str = "", error: str = ""
) -> RedirectResponse:
    _require_enabled(provider)
    if error or not code or not state:
        return _fail("provider_error", provider)
    return _finish(request, provider, code, state)


@router.post("/oauth/{provider}/callback")
def oauth_callback_post(
    provider: str,
    request: Request,
    code: Annotated[str, Form()] = "",
    state: Annotated[str, Form()] = "",
    error: Annotated[str, Form()] = "",
) -> RedirectResponse:
    """Apple's form_post callback (also harmless for the others)."""
    _require_enabled(provider)
    if error or not code or not state:
        return _fail("provider_error", provider)
    return _finish(request, provider, code, state)


__all__ = ["router"]
