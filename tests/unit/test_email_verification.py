"""Email verification at login + emailed password recovery (v1 launch).

The Brevo transport is faked at the ``core.email`` seam — no real
email is sent by the suite. Covered:

- provider ON: new registrations start unverified, get no session,
  and are blocked at login with 403 ``email_not_verified`` (not 401);
  the emailed token verifies them (single-use, expiring, wrong-token
  and mismatched-email rejection); resend invalidates the old token;
- grandfathering: an account created before the provider was enabled
  (or with it off) logs in fine with the provider on;
- provider OFF: registration + login behave exactly as before;
- OAuth accounts are never gated (the provider verified the email);
- forgot-password: identical response for existing vs unknown
  emails; the emailed reset completes, kills prior sessions, and is
  single-use; transport failure is reported honestly (nothing sent);
- change-password: wrong-current and same-as-current rejection,
  other-session revocation.
"""

from __future__ import annotations

import re
import time  # noqa: F401
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
import pytest
from apps.api.core import email as email_core
from apps.api.core import oauth
from apps.api.core.config import settings
from apps.api.core.security import hash_api_key, key_id_for_hash
from apps.api.main import create_app
from fastapi.testclient import TestClient

ADMIN_KEY = "am_admin_test-key"
HASHES = hash_api_key(ADMIN_KEY)
ADMIN_ID = key_id_for_hash(hash_api_key(ADMIN_KEY))
PASSWORD = "correct horse battery"
NEW_PASSWORD = "a brand new passphrase"


class FakeTransport:
    """Captures sends; ``fail=True`` simulates a Brevo outage."""

    def __init__(self) -> None:
        self.sent: list[dict[str, str]] = []
        self.fail = False

    def __call__(self, to: str, subject: str, html: str, text: str) -> email_core.EmailResult:
        if self.fail:
            return email_core.EmailResult(sent=False, reason="transport_error")
        self.sent.append({"to": to, "subject": subject, "html": html, "text": text})
        return email_core.EmailResult(sent=True, reason="ok")


@pytest.fixture()
def transport(monkeypatch: pytest.MonkeyPatch) -> FakeTransport:
    fake = FakeTransport()
    monkeypatch.setattr(email_core, "_brevo_transport", fake)
    return fake


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(settings, "api_key_hashes", HASHES)
    monkeypatch.setattr(settings, "api_key_tiers", f"{ADMIN_ID}:admin")
    return TestClient(create_app())


@pytest.fixture()
def provider_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "brevo_api_key", "test-brevo-key")
    monkeypatch.setattr(settings, "brevo_sender", "sender@example.com")


def _enable_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "brevo_api_key", "test-brevo-key")
    monkeypatch.setattr(settings, "brevo_sender", "sender@example.com")


def _token_from(message: dict[str, str]) -> str:
    match = re.search(r"token=([A-Za-z0-9_-]+)", message["text"])
    assert match, message["text"]
    return match.group(1)


def _register(client: TestClient, email: str, password: str = PASSWORD) -> Any:
    return client.post("/v1/auth/register", json={"email": email, "password": password})


def _login(client: TestClient, email: str, password: str = PASSWORD) -> Any:
    return client.post("/v1/auth/login", json={"email": email, "password": password})


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _old_token(user_id: str, email: str) -> str:
    now = datetime.now(UTC)
    payload = {
        "sub": user_id,
        "email": email,
        "type": "access",
        "iat": now - timedelta(hours=1),
        "exp": now + timedelta(minutes=30),
    }
    return jwt.encode(payload, settings.secret_key, algorithm="HS256")


# --- provider ON: the gate -------------------------------------------------------


def test_unverified_registration_blocked_until_verified(
    client: TestClient, provider_on: None, transport: FakeTransport
) -> None:
    response = _register(client, "new@example.com")
    assert response.status_code == 201, response.text
    body = response.json()
    # Honest state: verification required, NO session issued.
    assert body["email_verification_required"] is True
    assert body["access_token"] is None
    assert body["user"]["email_verified"] is False
    # Exactly one verification email, carrying the token link.
    assert len(transport.sent) == 1
    token = _token_from(transport.sent[0])
    assert "verify.html" in transport.sent[0]["text"]

    # Login is gated: 403 with the machine-readable code, NOT a 401.
    gated = _login(client, "new@example.com")
    assert gated.status_code == 403, gated.text
    assert gated.json()["detail"]["code"] == "email_not_verified"

    # Wrong token and mismatched email are rejected uniformly.
    wrong = client.post(
        "/v1/auth/verify-email",
        json={"email": "new@example.com", "token": "z" * 32},
    )
    assert wrong.status_code == 400
    mismatch = client.post(
        "/v1/auth/verify-email",
        json={"email": "other@example.com", "token": token},
    )
    assert mismatch.status_code == 400

    # The real token verifies; login now works.
    verified = client.post(
        "/v1/auth/verify-email", json={"email": "new@example.com", "token": token}
    )
    assert verified.status_code == 200, verified.text
    ok = _login(client, "new@example.com")
    assert ok.status_code == 200
    assert ok.json()["access_token"]

    # The token is single-use.
    replay = client.post("/v1/auth/verify-email", json={"email": "new@example.com", "token": token})
    assert replay.status_code == 400


def test_resend_invalidates_old_token(
    client: TestClient, provider_on: None, transport: FakeTransport
) -> None:
    _register(client, "resend@example.com")
    old_token = _token_from(transport.sent[-1])

    resent = client.post("/v1/auth/verify-email/resend", json={"email": "resend@example.com"})
    assert resent.status_code == 200
    assert len(transport.sent) == 2
    new_token = _token_from(transport.sent[-1])
    assert new_token != old_token

    stale = client.post(
        "/v1/auth/verify-email", json={"email": "resend@example.com", "token": old_token}
    )
    assert stale.status_code == 400
    fresh = client.post(
        "/v1/auth/verify-email", json={"email": "resend@example.com", "token": new_token}
    )
    assert fresh.status_code == 200

    # Resend is anti-enumeration-safe: unknown and already-verified
    # emails get the identical response, and nothing more is sent.
    unknown = client.post("/v1/auth/verify-email/resend", json={"email": "ghost@example.com"})
    done = client.post("/v1/auth/verify-email/resend", json={"email": "resend@example.com"})
    assert unknown.status_code == done.status_code == 200
    assert unknown.json() == done.json()
    assert len(transport.sent) == 2


def test_verification_token_expiry(
    client: TestClient, provider_on: None, transport: FakeTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    from apps.api.routes import auth as auth_routes

    monkeypatch.setattr(auth_routes, "VERIFICATION_TOKEN_TTL_HOURS", -1)
    _register(client, "expired@example.com")
    token = _token_from(transport.sent[-1])
    response = client.post(
        "/v1/auth/verify-email", json={"email": "expired@example.com", "token": token}
    )
    assert response.status_code == 400
    assert _login(client, "expired@example.com").status_code == 403


def test_grandfathered_account_logs_in_with_provider_on(
    client: TestClient, transport: FakeTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Account created while the provider was OFF (today's behaviour).
    body = _register(client, "old@example.com").json()
    assert body["access_token"]
    # Provider switches on afterwards: the pre-existing account is
    # grandfathered verified and is NOT gated.
    _enable_provider(monkeypatch)
    assert _login(client, "old@example.com").status_code == 200
    assert transport.sent == []


def test_oauth_account_is_not_gated(
    client: TestClient, provider_on: None, transport: FakeTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "google_client_id", "google-client-id")
    monkeypatch.setattr(settings, "google_client_secret", "google-secret")
    profile = oauth.Profile("g-123", "oauth@example.com", True)
    monkeypatch.setattr(oauth, "exchange_code", lambda provider, code: {"access_token": "tok"})
    monkeypatch.setattr(oauth, "fetch_profile", lambda provider, tokens: profile)

    start = client.get("/v1/auth/oauth/google/start", follow_redirects=False)
    assert start.status_code == 302
    from urllib.parse import parse_qs, urlparse

    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    callback = client.get(
        f"/v1/auth/oauth/google/callback?code=abc&state={state}", follow_redirects=False
    )
    assert callback.status_code == 302, callback.text
    # No verification email was needed, and the issued session's /me
    # shows the account verified — the gate can never hold it.
    assert transport.sent == []
    location = callback.headers["location"]
    assert "oauth_error" not in location
    token = location.split("#am_token=")[1]
    me = client.get("/v1/auth/me", headers=_bearer(token))
    assert me.status_code == 200, me.text
    assert me.json()["email_verified"] is True


# --- provider OFF: degrade path ----------------------------------------------------


def test_provider_off_registration_and_login_unchanged(
    client: TestClient, transport: FakeTransport
) -> None:
    assert settings.brevo_api_key == ""  # fixture default: unconfigured
    body = _register(client, "plain@example.com")
    assert body.status_code == 201
    payload = body.json()
    assert payload["access_token"]
    assert payload["email_verification_required"] is False
    assert payload["user"]["email_verified"] is True
    assert _login(client, "plain@example.com").status_code == 200
    assert transport.sent == []


def test_transport_failure_is_honest(
    client: TestClient, provider_on: None, transport: FakeTransport
) -> None:
    transport.fail = True
    # Registration still succeeds and reports the verification-required
    # state truthfully; the send outcome is recorded as failed in the
    # dispatch log/result, never claimed sent.
    result = email_core.send_email("a@b.co", "s", "<p>x</p>", "x")
    assert result.sent is False and result.reason == "transport_error"
    body = _register(client, "fail@example.com")
    assert body.status_code == 201
    assert body.json()["email_verification_required"] is True
    assert transport.sent == []  # nothing was delivered


# --- forgot password ---------------------------------------------------------------


def _register_verified(client: TestClient, email: str) -> None:
    body = _register(client, email).json()
    assert body["access_token"]


def test_forgot_password_anti_enumeration_and_completion(
    client: TestClient, transport: FakeTransport, provider_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Register with provider OFF so the account starts verified, then
    # enable the provider for the recovery flow.
    monkeypatch.setattr(settings, "brevo_api_key", "")
    monkeypatch.setattr(settings, "brevo_sender", "")
    _register_verified(client, "forgot@example.com")
    session = _login(client, "forgot@example.com").json()["access_token"]
    user_id = client.get("/v1/auth/me", headers=_bearer(session)).json()["id"]
    old_jwt = _old_token(user_id, "forgot@example.com")
    _enable_provider(monkeypatch)

    existing = client.post("/v1/auth/password-reset/request", json={"email": "forgot@example.com"})
    missing = client.post("/v1/auth/password-reset/request", json={"email": "ghost@example.com"})
    # Indistinguishable: same status, same body; only the real
    # account produced an email.
    assert existing.status_code == missing.status_code == 200
    assert existing.json() == missing.json()
    assert len(transport.sent) == 1
    assert "reset-password.html" in transport.sent[0]["text"]
    token = _token_from(transport.sent[0])

    done = client.post(
        "/v1/auth/password-reset/confirm",
        json={"email": "forgot@example.com", "token": token, "new_password": NEW_PASSWORD},
    )
    assert done.status_code == 200, done.text
    # Prior sessions are revoked by the reset (session cutoff).
    assert client.get("/v1/auth/me", headers=_bearer(old_jwt)).status_code == 401
    # Single-use.
    replay = client.post(
        "/v1/auth/password-reset/confirm",
        json={"email": "forgot@example.com", "token": token, "new_password": NEW_PASSWORD},
    )
    assert replay.status_code == 400
    # Old password dead, new password works (and is not gated).
    assert _login(client, "forgot@example.com").status_code == 401
    assert _login(client, "forgot@example.com", NEW_PASSWORD).status_code == 200


def test_forgot_password_provider_off_sends_nothing(
    client: TestClient, transport: FakeTransport
) -> None:
    _register_verified(client, "off@example.com")
    response = client.post("/v1/auth/password-reset/request", json={"email": "off@example.com"})
    # Generic response either way — but with no provider configured
    # nothing is sent and nothing claims otherwise.
    assert response.status_code == 200
    assert transport.sent == []
    result = email_core.send_email("off@example.com", "s", "<p>x</p>", "x")
    assert result.sent is False and result.reason == "no_provider"


def test_token_substrate_expiry_and_single_use(tmp_path: Any) -> None:
    """Expired tokens never consume; live tokens consume exactly once.

    Exercised on the database backend (the production substrate),
    for both token kinds.
    """
    pytest.importorskip("aiosqlite")
    from apps.api.core import persistence
    from apps.api.core.security import hash_api_key

    url = f"sqlite+aiosqlite:///{tmp_path / 'tokens.db'}"
    backend = persistence.DatabaseBackend(url)
    try:
        past = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
        future = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
        backend.save_reset_token(hash_api_key("expired-reset"), "u-1", past)
        assert backend.consume_reset_token(hash_api_key("expired-reset")) is None
        backend.save_verification_token(hash_api_key("expired-verify"), "u-1", past)
        assert backend.consume_verification_token(hash_api_key("expired-verify")) is None

        backend.save_reset_token(hash_api_key("live-reset"), "u-1", future)
        assert backend.consume_reset_token(hash_api_key("live-reset")) == "u-1"
        assert backend.consume_reset_token(hash_api_key("live-reset")) is None
        backend.save_verification_token(hash_api_key("live-verify"), "u-1", future)
        assert backend.consume_verification_token(hash_api_key("live-verify")) == "u-1"
        assert backend.consume_verification_token(hash_api_key("live-verify")) is None
        # Cross-kind: a reset token hash means nothing to verification.
        backend.save_reset_token(hash_api_key("kind-reset"), "u-1", future)
        assert backend.consume_verification_token(hash_api_key("kind-reset")) is None
    finally:
        backend.close()


def test_ensure_hook_grandfathers_existing_rows(tmp_path: Any) -> None:
    """The ensure-mode ALTER backfills pre-existing users as verified."""
    import sqlite3

    from apps.api.core import persistence
    from sqlalchemy import create_engine

    db = tmp_path / "legacy.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE users (id VARCHAR(36) PRIMARY KEY, email VARCHAR(320), "
        "password_hash TEXT, tier VARCHAR(16), created_at VARCHAR(40), "
        "is_active INTEGER)"
    )
    conn.execute("INSERT INTO users VALUES ('u-old', 'legacy@example.com', 'h', 'trial', '', 1)")
    conn.commit()
    conn.close()

    engine = create_engine(f"sqlite:///{db}")
    with engine.begin() as sync_conn:
        persistence._ensure_email_verified_column(sync_conn)
        # Idempotent: a second run is a no-op.
        persistence._ensure_email_verified_column(sync_conn)
    check = sqlite3.connect(db)
    try:
        row = check.execute("SELECT email_verified FROM users WHERE id='u-old'").fetchone()
    finally:
        check.close()
    assert row == (1,)


# --- change password -----------------------------------------------------------------


def test_change_password_rejections_and_revocation(client: TestClient) -> None:
    body = _register(client, "chg2@example.com").json()
    token = body["access_token"]
    user_id = body["user"]["id"]

    wrong = client.post(
        "/v1/auth/change-password",
        json={"current_password": "not the password", "new_password": NEW_PASSWORD},
        headers=_bearer(token),
    )
    assert wrong.status_code == 401

    same = client.post(
        "/v1/auth/change-password",
        json={"current_password": PASSWORD, "new_password": PASSWORD},
        headers=_bearer(token),
    )
    assert same.status_code == 400, same.text

    old_jwt = _old_token(user_id, "chg2@example.com")
    assert client.get("/v1/auth/me", headers=_bearer(old_jwt)).status_code == 200
    changed = client.post(
        "/v1/auth/change-password",
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
        headers=_bearer(token),
    )
    assert changed.status_code == 200, changed.text
    # Other sessions revoked; the fresh token from the response works.
    assert client.get("/v1/auth/me", headers=_bearer(old_jwt)).status_code == 401
    assert (
        client.get("/v1/auth/me", headers=_bearer(changed.json()["access_token"])).status_code
        == 200
    )
