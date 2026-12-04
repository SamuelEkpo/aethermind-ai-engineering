"""Social-login routes: provider discovery, start, and callbacks.

``GET /v1/auth/providers`` is public and lists ONLY the providers
Samuel has actually configured — the login page renders its buttons
from this response, so an unconfigured provider never shows a dead
button (see docs/oauth-setup.md).

Callbacks: GET for Google/GitHub, form POST for Apple (form_post).
Success redirects to the site dashboard with the session JWT in the
URL fragment; failure redirects to the login page with a generic
``oauth_error`` code. Provider errors are logged, never surfaced.
"""

from __future__ import annotations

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


@router.get("/oauth/{provider}/start")
def oauth_start(provider: str) -> RedirectResponse:
    _require_enabled(provider)
    nonce = secrets.token_urlsafe(24)
    state = oauth.make_state(provider, nonce)
    return RedirectResponse(url=oauth.build_authorize_url(provider, state, nonce), status_code=302)


def _finish(request: Request, provider: str, code: str, state: str) -> RedirectResponse:
    try:
        oauth.parse_state(state, provider)
        tokens = oauth.exchange_code(provider, code)
        profile = oauth.fetch_profile(provider, tokens)
        user = oauth.find_or_create_user(request, provider, profile)
    except oauth.OAuthError as exc:
        return _fail(exc.code, provider)
    token = auth.create_access_token(user)
    # Fragment delivery: never in a server log or Referer header.
    return RedirectResponse(url=_site_url(f"/dashboard.html#am_token={token}"), status_code=302)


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
