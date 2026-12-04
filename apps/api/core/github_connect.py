"""Connect GitHub — OAuth repo access for customer accounts.

This is deliberately separate from GitHub *social login*
(``apps/api/core/oauth.py``): social login proves identity and holds
no repo access, while this flow requests ``repo`` scope so the agent
can list and clone the customer's own repositories (including private
ones). It ships as the OAuth fallback described in
docs/private-repos.md — a GitHub App with installation tokens remains
the preferred long-term design, but it cannot be registered or tested
end-to-end from this codebase alone (it needs Samuel to create the
App in GitHub settings), whereas the OAuth App flow is completable
with two env vars.

Credential rules (the reason this design is acceptable):

- the access token is stored **server-side only**, in the user store,
  and is never returned by any endpoint after connect;
- it is used only for GitHub API calls made on behalf of the owning
  user, and for clones via :func:`customer_repos.github_auth_env`
  (environment channel — never argv, never the URL, never persisted);
- a customer can only ever list/clone repos *their own token* can
  reach, and ingestion lands in the repo bucket of *their own* API
  key, verified against the user store in the route;
- the stored token is encrypted at rest (see core/token_crypto.py);
- disconnect deletes the stored token immediately AND revokes it at
  GitHub (best effort — see :func:`revoke_token`);
- the connect ``state`` is one-time and initiation-bound: the nonce
  minted by the authenticated /connect/start call is consumed by
  the callback (see :func:`begin_connect`/:func:`consume_connect_state`).
"""

from __future__ import annotations

import hashlib
import secrets
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import httpx
import jwt
import structlog
from fastapi import HTTPException

from apps.api.core.config import settings

log = structlog.get_logger(__name__)

_AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
_TOKEN_URL = "https://github.com/login/oauth/access_token"
_API_BASE = "https://api.github.com"
_STATE_TYPE = "github_connect_state"
_STATE_TTL_MINUTES = 10
_SCOPE = "repo"


class GitHubConnectError(HTTPException):
    """A connect-flow failure with a client-facing status and detail."""


def connect_configured() -> bool:
    return settings.github_connect_enabled


def redirect_uri() -> str:
    return f"{settings.api_public_base_url}/v1/auth/github/connect/callback"


# ---------------------------------------------------------------------------
# Signed state (binds the OAuth round-trip to the initiating user)
# ---------------------------------------------------------------------------


def make_state(user_id: str, nonce: str = "") -> str:
    now = datetime.now(UTC)
    payload = {
        "sub": user_id,
        "type": _STATE_TYPE,
        "nonce": nonce,
        "iat": now,
        "exp": now + timedelta(minutes=_STATE_TTL_MINUTES),
    }
    return jwt.encode(payload, settings.secret_key, algorithm="HS256")


def parse_state_claims(token: str) -> tuple[str, str]:
    """Return (user id, nonce) a connect state token names; 400 otherwise."""
    try:
        payload = jwt.decode(token, settings.secret_key, algorithms=["HS256"])
    except jwt.PyJWTError as exc:
        raise GitHubConnectError(400, "Invalid or expired GitHub connect state.") from exc
    if payload.get("type") != _STATE_TYPE or not isinstance(payload.get("sub"), str):
        raise GitHubConnectError(400, "Invalid or expired GitHub connect state.")
    return str(payload["sub"]), str(payload.get("nonce") or "")


def parse_state(token: str) -> str:
    """Return the user id a connect state token names; 400 otherwise."""
    return parse_state_claims(token)[0]


# One-time, initiation-bound state (audit finding M-7): the social
# login flow binds its state to the initiating browser with a cookie;
# the connect flow starts from an authenticated API call (no browser
# navigation to carry a cookie from), so instead the nonce minted at
# /connect/start is recorded server-side against the initiating
# account and CONSUMED by the callback. A state token therefore works
# exactly once, only within its TTL, and only for a flow an
# authenticated session of the same account actually started — a
# leaked or replayed callback URL is useless. The registry is
# process-local with a 10-minute TTL, the same single-instance
# caveat as the rate limiter (docs/production-readiness.md).
_PENDING_STATES: dict[str, tuple[str, float]] = {}
_PENDING_LOCK = threading.Lock()


def _nonce_key(nonce: str) -> str:
    return hashlib.sha256(nonce.encode("utf-8")).hexdigest()


def begin_connect(user_id: str) -> str:
    """Start a connect flow: mint a one-time nonce and the authorize URL."""
    nonce = secrets.token_urlsafe(24)
    now = time.time()
    with _PENDING_LOCK:
        expired = [k for k, (_, exp) in _PENDING_STATES.items() if exp <= now]
        for key in expired:
            del _PENDING_STATES[key]
        _PENDING_STATES[_nonce_key(nonce)] = (user_id, now + _STATE_TTL_MINUTES * 60)
    return build_authorize_url(user_id, state=make_state(user_id, nonce))


def consume_connect_state(token: str) -> str:
    """Validate a callback state and burn it; return the user id.

    Raises 400 for a bad signature, an unknown/already-used nonce, a
    nonce minted for a different account, or an expired flow.
    """
    user_id, nonce = parse_state_claims(token)
    if not nonce:
        raise GitHubConnectError(400, "Invalid or expired GitHub connect state.")
    with _PENDING_LOCK:
        pending = _PENDING_STATES.pop(_nonce_key(nonce), None)
    if pending is None or pending[0] != user_id or pending[1] <= time.time():
        raise GitHubConnectError(400, "Invalid or expired GitHub connect state.")
    return user_id


def build_authorize_url(user_id: str, *, state: str | None = None) -> str:
    params = {
        "client_id": settings.github_connect_client_id,
        "redirect_uri": redirect_uri(),
        "scope": _SCOPE,
        "state": state if state is not None else make_state(user_id),
    }
    return f"{_AUTHORIZE_URL}?{urlencode(params)}"


# ---------------------------------------------------------------------------
# GitHub API (httpx; client injectable for tests)
# ---------------------------------------------------------------------------


def _client(client: httpx.Client | None) -> httpx.Client:
    return client if client is not None else httpx.Client(timeout=30.0)


def exchange_code(code: str, *, client: httpx.Client | None = None) -> dict[str, Any]:
    """Swap the OAuth code for an access token; raises 502 on failure."""
    http = _client(client)
    try:
        response = http.post(
            _TOKEN_URL,
            data={
                "client_id": settings.github_connect_client_id,
                "client_secret": settings.github_connect_client_secret,
                "code": code,
                "redirect_uri": redirect_uri(),
            },
            headers={"Accept": "application/json"},
        )
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("github_connect_token_exchange_failed", error=repr(exc))
        raise GitHubConnectError(502, "GitHub token exchange failed.") from exc
    if not isinstance(data, dict) or not data.get("access_token"):
        log.warning("github_connect_token_exchange_failed", error="no access_token in response")
        raise GitHubConnectError(502, "GitHub token exchange failed.")
    return data


def _api_get(path: str, access_token: str, *, client: httpx.Client | None = None) -> Any:
    http = _client(client)
    try:
        response = http.get(
            f"{_API_BASE}{path}",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        response.raise_for_status()
        return response.json()
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("github_api_failed", path=path, error=repr(exc))
        raise GitHubConnectError(502, "GitHub API request failed.") from exc


def revoke_token(access_token: str, *, client: httpx.Client | None = None) -> bool:
    """Best-effort revocation of a connect token at GitHub (audit H-2).

    ``DELETE /applications/{client_id}/token`` with the OAuth app's
    own credentials. Disconnect used to delete only the local row, so
    a token the customer believed disconnected stayed valid anywhere
    else it might have leaked. Returns True when GitHub confirms the
    token is gone (204, or 404 — already invalid); False on any
    failure, which the caller logs — local deletion proceeds either
    way, because keeping a token we cannot revoke helps no one.
    """
    if not settings.github_connect_client_id or not settings.github_connect_client_secret:
        return False
    http = _client(client)
    try:
        response = http.request(
            "DELETE",
            f"{_API_BASE}/applications/{settings.github_connect_client_id}/token",
            auth=(
                settings.github_connect_client_id,
                settings.github_connect_client_secret,
            ),
            json={"access_token": access_token},
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
    except httpx.HTTPError as exc:
        log.warning("github_token_revoke_failed", error=repr(exc))
        return False
    if response.status_code in (204, 404):
        return True
    log.warning("github_token_revoke_failed", status_code=response.status_code)
    return False


def fetch_login(access_token: str, *, client: httpx.Client | None = None) -> str:
    data = _api_get("/user", access_token, client=client)
    login = data.get("login") if isinstance(data, dict) else None
    if not login:
        raise GitHubConnectError(502, "GitHub API request failed.")
    return str(login)


def list_repos(access_token: str, *, client: httpx.Client | None = None) -> list[dict[str, Any]]:
    """The connected account's repos (owner + collaborator), newest first."""
    data = _api_get(
        "/user/repos?per_page=100&sort=updated&affiliation=owner,collaborator",
        access_token,
        client=client,
    )
    if not isinstance(data, list):
        raise GitHubConnectError(502, "GitHub API request failed.")
    repos: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict) or not item.get("full_name"):
            continue
        repos.append(
            {
                "full_name": str(item["full_name"]),
                "name": str(item.get("name") or ""),
                "private": bool(item.get("private")),
                "language": str(item["language"]) if item.get("language") else None,
                "clone_url": str(item.get("clone_url") or ""),
                "updated_at": str(item.get("updated_at") or ""),
            }
        )
    return repos


def fetch_repo(
    access_token: str, full_name: str, *, client: httpx.Client | None = None
) -> dict[str, Any]:
    """One repo by full name — the ownership/access check before ingest."""
    data = _api_get(f"/repos/{full_name}", access_token, client=client)
    if not isinstance(data, dict) or not data.get("clone_url"):
        raise GitHubConnectError(502, "GitHub API request failed.")
    return {
        "full_name": str(data.get("full_name") or full_name),
        "private": bool(data.get("private")),
        "clone_url": str(data["clone_url"]),
    }


__all__ = [
    "GitHubConnectError",
    "begin_connect",
    "build_authorize_url",
    "connect_configured",
    "consume_connect_state",
    "exchange_code",
    "fetch_login",
    "fetch_repo",
    "list_repos",
    "make_state",
    "parse_state",
    "parse_state_claims",
    "redirect_uri",
    "revoke_token",
]
