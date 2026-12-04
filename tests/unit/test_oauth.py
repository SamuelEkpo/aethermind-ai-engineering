"""Social login (OAuth 2.0 / OIDC): providers, flow, linking, honesty.

Provider token/userinfo endpoints are mocked at the ``core.oauth``
seam — no live OAuth happens in tests. Covered:
- GET /v1/auth/providers lists ONLY configured providers;
- start redirects to the provider with a signed state; unknown or
  unconfigured providers are refused (no dead buttons server-side);
- callback creates an account on first sign-in, links by verified
  email to an existing password account, and reuses the identity on
  later sign-ins (Apple sends email only once);
- unverified provider email never creates/links an account;
- tampered state is rejected; failures redirect to the login page
  with a generic code, never a token;
- the issued session token works with the normal account system and
  the user's minted API keys plug into quota/repo isolation;
- Apple's ES256 client secret is a correctly-headed JWT.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
from apps.api.core import oauth
from apps.api.core.config import settings
from apps.api.core.security import hash_api_key, key_id_for_hash
from apps.api.main import create_app
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

ADMIN_KEY = "am_admin_test-key"
HASHES = hash_api_key(ADMIN_KEY)
ADMIN_ID = key_id_for_hash(hash_api_key(ADMIN_KEY))
PASSWORD = "correct horse battery"


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(settings, "api_key_hashes", HASHES)
    monkeypatch.setattr(settings, "api_key_tiers", f"{ADMIN_ID}:admin")
    return TestClient(create_app(), follow_redirects=False)


def _enable_google(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "google_client_id", "google-client-id")
    monkeypatch.setattr(settings, "google_client_secret", "google-secret")


def _enable_github(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "github_client_id", "github-client-id")
    monkeypatch.setattr(settings, "github_client_secret", "github-secret")


def _apple_p8() -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def _enable_apple(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "apple_client_id", "com.example.aethermind")
    monkeypatch.setattr(settings, "apple_team_id", "TEAMID1234")
    monkeypatch.setattr(settings, "apple_key_id", "KEYID12345")
    monkeypatch.setattr(settings, "apple_private_key", _apple_p8())


def _mock_flow(
    monkeypatch: pytest.MonkeyPatch,
    profile: oauth.Profile,
) -> None:
    monkeypatch.setattr(oauth, "exchange_code", lambda provider, code: {"access_token": "tok"})
    monkeypatch.setattr(oauth, "fetch_profile", lambda provider, tokens: profile)


def _start(client: TestClient, provider: str) -> tuple[str, str]:
    response = client.get(f"/v1/auth/oauth/{provider}/start")
    assert response.status_code == 302, response.text
    location = response.headers["location"]
    query = parse_qs(urlparse(location).query)
    return location, query["state"][0]


def _callback_token(response: Any) -> str:
    assert response.status_code == 302, response.text
    location = response.headers["location"]
    assert "#am_token=" in location, location
    return location.split("#am_token=", 1)[1]


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# --- provider discovery (the honesty rule) ------------------------------------


def test_providers_empty_when_nothing_configured(client: TestClient) -> None:
    assert client.get("/v1/auth/providers").json() == {"providers": []}


def test_providers_lists_only_configured(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_google(monkeypatch)
    assert client.get("/v1/auth/providers").json() == {"providers": ["google"]}
    _enable_github(monkeypatch)
    assert client.get("/v1/auth/providers").json() == {"providers": ["google", "github"]}
    _enable_apple(monkeypatch)
    assert client.get("/v1/auth/providers").json() == {"providers": ["google", "github", "apple"]}


def test_partial_credentials_do_not_enable_provider(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "google_client_id", "id-only-no-secret")
    assert client.get("/v1/auth/providers").json() == {"providers": []}
    assert client.get("/v1/auth/oauth/google/start").status_code == 503


def test_start_unknown_and_unconfigured_providers_refused(client: TestClient) -> None:
    assert client.get("/v1/auth/oauth/myspace/start").status_code == 404
    assert client.get("/v1/auth/oauth/google/start").status_code == 503


# --- authorize redirect ---------------------------------------------------------


def test_google_start_redirects_with_state_and_registered_redirect_uri(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_google(monkeypatch)
    location, state = _start(client, "google")
    parsed = urlparse(location)
    assert parsed.netloc == "accounts.google.com"
    query = parse_qs(parsed.query)
    assert query["client_id"] == ["google-client-id"]
    assert query["redirect_uri"] == [
        "https://aethermind-api-5xm2.onrender.com/v1/auth/oauth/google/callback"
    ]
    assert query["response_type"] == ["code"]
    assert oauth.parse_state(state, "google")  # signed state validates


def test_apple_start_uses_form_post(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_apple(monkeypatch)
    location, _state = _start(client, "apple")
    query = parse_qs(urlparse(location).query)
    assert query["response_mode"] == ["form_post"]
    assert query["redirect_uri"] == [
        "https://aethermind-api-5xm2.onrender.com/v1/auth/oauth/apple/callback"
    ]


def test_apple_client_secret_is_es256_jwt(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_apple(monkeypatch)
    secret = oauth._apple_client_secret()
    header = jwt.get_unverified_header(secret)
    assert header["alg"] == "ES256"
    assert header["kid"] == "KEYID12345"
    claims = jwt.decode(secret, options={"verify_signature": False})
    assert claims["iss"] == "TEAMID1234"
    assert claims["sub"] == "com.example.aethermind"
    assert claims["aud"] == "https://appleid.apple.com"


# --- callback: account creation, linking, reuse ---------------------------------


def test_google_callback_creates_account_and_session(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_google(monkeypatch)
    _mock_flow(monkeypatch, oauth.Profile("g-123", "New@Example.com", True))
    _loc, state = _start(client, "google")
    response = client.get(f"/v1/auth/oauth/google/callback?code=abc&state={state}")
    token = _callback_token(response)
    me = client.get("/v1/auth/me", headers=_bearer(token))
    assert me.status_code == 200
    assert me.json()["email"] == "new@example.com"  # normalised
    assert me.json()["tier"] == "trial"


def test_oauth_user_can_mint_working_api_key(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_google(monkeypatch)
    _mock_flow(monkeypatch, oauth.Profile("g-777", "dev@example.com", True))
    _loc, state = _start(client, "google")
    token = _callback_token(client.get(f"/v1/auth/oauth/google/callback?code=abc&state={state}"))
    created = client.post("/v1/auth/keys", json={"label": "cli"}, headers=_bearer(token))
    assert created.status_code == 201
    usage = client.get("/v1/usage", headers={"X-API-Key": created.json()["api_key"]})
    assert usage.status_code == 200
    assert usage.json()["tier"] == "trial"


def test_callback_links_to_existing_password_account_by_verified_email(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    registered = client.post(
        "/v1/auth/register", json={"email": "sam@example.com", "password": PASSWORD}
    )
    assert registered.status_code == 201
    user_id = registered.json()["user"]["id"]

    _enable_github(monkeypatch)
    _mock_flow(monkeypatch, oauth.Profile("gh-42", "sam@example.com", True))
    _loc, state = _start(client, "github")
    token = _callback_token(client.get(f"/v1/auth/oauth/github/callback?code=abc&state={state}"))
    me = client.get("/v1/auth/me", headers=_bearer(token))
    assert me.json()["id"] == user_id  # same account, not a duplicate
    # And the password login still works on the linked account.
    login = client.post("/v1/auth/login", json={"email": "sam@example.com", "password": PASSWORD})
    assert login.status_code == 200


def test_second_signin_reuses_identity_even_without_email(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Apple only sends email on first authorization — identity must win."""
    _enable_apple(monkeypatch)
    _mock_flow(monkeypatch, oauth.Profile("apple-sub-1", "first@example.com", True))
    _loc, state = _start(client, "apple")
    first = client.post("/v1/auth/oauth/apple/callback", data={"code": "abc", "state": state})
    first_token = _callback_token(first)

    _mock_flow(monkeypatch, oauth.Profile("apple-sub-1", None, False))
    _loc, state = _start(client, "apple")
    second = client.post("/v1/auth/oauth/apple/callback", data={"code": "abc", "state": state})
    second_token = _callback_token(second)
    me_first = client.get("/v1/auth/me", headers=_bearer(first_token)).json()
    me_second = client.get("/v1/auth/me", headers=_bearer(second_token)).json()
    assert me_first["id"] == me_second["id"]


# --- refusal paths ----------------------------------------------------------------


def test_unverified_email_never_creates_or_links(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_google(monkeypatch)
    _mock_flow(monkeypatch, oauth.Profile("g-999", "ghost@example.com", False))
    _loc, state = _start(client, "google")
    response = client.get(f"/v1/auth/oauth/google/callback?code=abc&state={state}")
    location = response.headers["location"]
    assert "oauth_error=unverified_email" in location
    assert "am_token" not in location
    # No account was created behind the scenes.
    login = client.post("/v1/auth/login", json={"email": "ghost@example.com", "password": PASSWORD})
    assert login.status_code == 401


def test_tampered_state_rejected(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_google(monkeypatch)
    _mock_flow(monkeypatch, oauth.Profile("g-1", "a@example.com", True))
    response = client.get("/v1/auth/oauth/google/callback?code=abc&state=forged-state")
    assert "oauth_error=state" in response.headers["location"]


def test_provider_error_redirects_without_token(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_google(monkeypatch)
    response = client.get("/v1/auth/oauth/google/callback?error=access_denied")
    location = response.headers["location"]
    assert "oauth_error=provider_error" in location
    assert "am_token" not in location


def test_state_for_another_provider_rejected(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_google(monkeypatch)
    _enable_github(monkeypatch)
    _mock_flow(monkeypatch, oauth.Profile("x", "a@example.com", True))
    _loc, google_state = _start(client, "google")
    response = client.get(f"/v1/auth/oauth/github/callback?code=abc&state={google_state}")
    assert "oauth_error=state" in response.headers["location"]
