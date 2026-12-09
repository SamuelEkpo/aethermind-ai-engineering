"""Customer accounts: register/login, JWT sessions, user API keys, isolation.

Covers the login feature end to end over HTTP:
- registration validation, bcrypt-only password storage, duplicate
  handling without user enumeration;
- login success/failure uniformity (unknown email == wrong password),
  /me, logout, tampered/expired tokens;
- user-minted API keys: shown once, stored by hash only, accepted by
  the API-key middleware, revocable, priced by the account's tier;
- cross-user isolation for keys, repos, and account usage;
- the dedicated login/register rate limiter;
- the admin-issued password-reset flow.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from apps.api.core import auth, customer_repos
from apps.api.core.config import settings
from apps.api.core.security import hash_api_key, key_id_for_hash
from apps.api.main import create_app
from fastapi.testclient import TestClient

ADMIN_KEY = "am_admin_test-key"
USER_KEY_ENV = "am_envuser_test-key"
HASHES = f"{hash_api_key(ADMIN_KEY)},{hash_api_key(USER_KEY_ENV)}"
ADMIN_ID = key_id_for_hash(hash_api_key(ADMIN_KEY))
PUBLIC = ["93.184.216.34"]

PASSWORD = "correct horse battery"
NEW_PASSWORD = "a fresh strong password"


def _public_resolver(_host: str) -> list[str]:
    return PUBLIC


def _fake_clone(_url: str, dest: Path, _timeout: int) -> None:
    dest.mkdir(parents=True)
    (dest / "alpha.py").write_text("def alpha_zebra():\n    return 1\n", encoding="utf-8")


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setattr(settings, "api_key_hashes", HASHES)
    monkeypatch.setattr(settings, "api_key_tiers", f"{ADMIN_ID}:admin")
    monkeypatch.setattr(settings, "customer_workspace_root", str(tmp_path / "ws"))
    monkeypatch.setattr(customer_repos, "clone_repo", _fake_clone)
    monkeypatch.setattr(customer_repos, "_default_resolver", _public_resolver)
    return TestClient(create_app())


def _register(client: TestClient, email: str, password: str = PASSWORD) -> dict[str, Any]:
    response = client.post("/v1/auth/register", json={"email": email, "password": password})
    assert response.status_code == 201, response.text
    return response.json()


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _make_key(client: TestClient, token: str, label: str = "main") -> dict[str, Any]:
    response = client.post("/v1/auth/keys", json={"label": label}, headers=_bearer(token))
    assert response.status_code == 201, response.text
    return response.json()


# --- registration & password storage -----------------------------------------


def test_register_returns_token_and_trial_user(client: TestClient) -> None:
    body = _register(client, "Ada@Example.com")
    assert body["token_type"] == "bearer"
    assert body["user"]["email"] == "ada@example.com"  # normalised
    assert body["user"]["tier"] == "trial"
    me = client.get("/v1/auth/me", headers=_bearer(body["access_token"]))
    assert me.status_code == 200
    assert me.json()["email"] == "ada@example.com"


def test_password_is_stored_bcrypt_only(client: TestClient) -> None:
    body = _register(client, "hash@example.com")
    from apps.api.core.persistence import InMemoryBackend, UserStoreFacade

    # Reach the store the app actually used and inspect the record.
    store = client.app.state.user_store  # type: ignore[attr-defined]
    assert isinstance(store, UserStoreFacade)
    assert isinstance(store.backend, InMemoryBackend)
    record = store.get_user_by_id(body["user"]["id"])
    assert record is not None
    assert record.password_hash.startswith("$2b$")
    assert PASSWORD not in record.password_hash
    assert auth.verify_password(PASSWORD, record.password_hash)
    assert not auth.verify_password("wrong password", record.password_hash)


def test_register_rejects_bad_email_and_short_password(client: TestClient) -> None:
    bad_email = client.post(
        "/v1/auth/register", json={"email": "not-an-email", "password": PASSWORD}
    )
    assert bad_email.status_code == 422
    short = client.post("/v1/auth/register", json={"email": "ok@example.com", "password": "short"})
    assert short.status_code == 422


def test_duplicate_registration_is_generic(client: TestClient) -> None:
    _register(client, "dup@example.com")
    again = client.post(
        "/v1/auth/register", json={"email": "dup@example.com", "password": PASSWORD}
    )
    assert again.status_code == 400
    # The message must not confirm the account exists.
    assert "already" not in again.json()["detail"].lower()
    assert "exists" not in again.json()["detail"].lower()


# --- login / session ------------------------------------------------------------


def test_login_success_and_uniform_failures(client: TestClient) -> None:
    _register(client, "login@example.com")
    ok = client.post("/v1/auth/login", json={"email": "login@example.com", "password": PASSWORD})
    assert ok.status_code == 200
    assert ok.json()["user"]["email"] == "login@example.com"

    wrong = client.post(
        "/v1/auth/login", json={"email": "login@example.com", "password": "nope-nope-nope"}
    )
    unknown = client.post(
        "/v1/auth/login", json={"email": "ghost@example.com", "password": "nope-nope-nope"}
    )
    assert wrong.status_code == unknown.status_code == 401
    # Identical body: no user enumeration.
    assert wrong.json() == unknown.json()


def test_me_requires_valid_token(client: TestClient) -> None:
    assert client.get("/v1/auth/me").status_code == 401
    assert client.get("/v1/auth/me", headers=_bearer("not-a-token")).status_code == 401
    body = _register(client, "tamper@example.com")
    token = body["access_token"]
    tampered = token[:-2] + ("aa" if not token.endswith("aa") else "bb")
    assert client.get("/v1/auth/me", headers=_bearer(tampered)).status_code == 401


def test_logout_requires_and_accepts_session(client: TestClient) -> None:
    assert client.post("/v1/auth/logout").status_code == 401
    body = _register(client, "out@example.com")
    response = client.post("/v1/auth/logout", headers=_bearer(body["access_token"]))
    assert response.status_code == 200


# --- user API keys ----------------------------------------------------------------


def test_user_key_full_lifecycle(client: TestClient) -> None:
    body = _register(client, "keys@example.com")
    created = _make_key(client, body["access_token"])
    raw = created["api_key"]
    assert raw.startswith("am_")
    assert created["revoked"] is False

    # The raw key works through the normal API-key middleware...
    usage = client.get("/v1/usage", headers={"X-API-Key": raw})
    assert usage.status_code == 200
    assert usage.json()["tier"] == "trial"  # priced by the account tier

    # ...is listed without the raw value ever reappearing...
    listed = client.get("/v1/auth/keys", headers=_bearer(body["access_token"]))
    assert listed.status_code == 200
    assert [k["key_id"] for k in listed.json()["keys"]] == [created["key_id"]]
    assert raw not in listed.text

    # ...and revoking it kills it immediately.
    revoked = client.delete(
        f"/v1/auth/keys/{created['key_id']}", headers=_bearer(body["access_token"])
    )
    assert revoked.status_code == 200
    assert client.get("/v1/usage", headers={"X-API-Key": raw}).status_code == 401
    # Second revoke is a 404 (already gone from the caller's perspective).
    again = client.delete(
        f"/v1/auth/keys/{created['key_id']}", headers=_bearer(body["access_token"])
    )
    assert again.status_code == 404


def test_models_catalogue_accepts_session_jwt(client: TestClient) -> None:
    """Regression (2026-12-09 login loop): GET /v1/models must accept
    a valid session JWT — the workspace loads it with the JWT on page
    load, and the old API-key-only 401 there wiped the browser
    session and bounced the user to login. An invalid JWT still
    401s, and the JWT exemption is scoped to that one read: other
    data endpoints stay API-key-only."""
    body = _register(client, "models-jwt@example.com")
    token = body["access_token"]
    ok = client.get("/v1/models", headers=_bearer(token))
    assert ok.status_code == 200, ok.text
    assert "models" in ok.json()
    bad = client.get("/v1/models", headers=_bearer(token + "tampered"))
    assert bad.status_code == 401, bad.text
    scoped = client.get("/v1/projects", headers=_bearer(token))
    assert scoped.status_code == 401, scoped.text


def test_env_keys_still_work_unchanged(client: TestClient) -> None:
    # Samuel's env-configured key path is untouched by the accounts feature.
    assert client.get("/v1/usage", headers={"X-API-Key": USER_KEY_ENV}).status_code == 200
    assert client.get("/v1/models", headers={"X-API-Key": ADMIN_KEY}).status_code == 200


def test_cross_user_isolation(client: TestClient) -> None:
    alice = _register(client, "alice@example.com")
    bob = _register(client, "bob@example.com")
    alice_key = _make_key(client, alice["access_token"], "alice-key")

    # Bob cannot see Alice's key in his list.
    bob_keys = client.get("/v1/auth/keys", headers=_bearer(bob["access_token"])).json()["keys"]
    assert bob_keys == []

    # Bob cannot revoke Alice's key (indistinguishable from nonexistent).
    stolen = client.delete(
        f"/v1/auth/keys/{alice_key['key_id']}", headers=_bearer(bob["access_token"])
    )
    assert stolen.status_code == 404
    assert client.get("/v1/usage", headers={"X-API-Key": alice_key["api_key"]}).status_code == 200

    # Alice ingests a repo with her key; Bob's key cannot search it and
    # his account usage does not include her key.
    headers_a = {"X-API-Key": alice_key["api_key"]}
    client.post(
        "/v1/repos/ingest", json={"git_url": "https://github.com/acme/alpha.git"}, headers=headers_a
    )
    repo_id = client.get("/v1/repos", headers=headers_a).json()["repos"][0]["repo_id"]
    bob_key = _make_key(client, bob["access_token"], "bob-key")
    search = client.get(
        "/v1/search",
        params={"q": "alpha_zebra", "repo_id": repo_id},
        headers={"X-API-Key": bob_key["api_key"]},
    )
    assert search.status_code == 404
    bob_usage = client.get("/v1/auth/usage", headers=_bearer(bob["access_token"])).json()
    assert [k["key_id"] for k in bob_usage["keys"]] == [bob_key["key_id"]]


def test_account_usage_aggregates_own_keys(client: TestClient) -> None:
    body = _register(client, "usage@example.com")
    key = _make_key(client, body["access_token"])
    headers = {"X-API-Key": key["api_key"]}
    assert client.get("/v1/search", params={"q": "BM25"}, headers=headers).status_code == 200
    usage = client.get("/v1/auth/usage", headers=_bearer(body["access_token"]))
    assert usage.status_code == 200
    data = usage.json()
    assert data["tier"] == "trial"
    assert data["searches"] == {"used": 1, "limit": 200}
    assert data["keys"][0]["searches"]["used"] == 1


# --- auth rate limiting -------------------------------------------------------------


def test_login_rate_limit(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    monkeypatch.setattr(settings, "auth_rate_limit_attempts", 3)
    monkeypatch.setattr(settings, "auth_rate_limit_window_seconds", 900)
    # Fresh limiter with the tightened settings (app state caches it).
    client.app.state.auth_limiter = auth.AuthRateLimiter(max_attempts=3, window_seconds=900)  # type: ignore[attr-defined]
    _register(client, "limited@example.com")
    client.app.state.auth_limiter = auth.AuthRateLimiter(max_attempts=3, window_seconds=900)  # type: ignore[attr-defined]
    for _ in range(3):
        response = client.post(
            "/v1/auth/login", json={"email": "limited@example.com", "password": "bad-password"}
        )
        assert response.status_code == 401
    blocked = client.post(
        "/v1/auth/login", json={"email": "limited@example.com", "password": "bad-password"}
    )
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1


# --- password reset (admin-issued) ---------------------------------------------------


def test_password_reset_flow(client: TestClient) -> None:
    _register(client, "reset@example.com")
    # A non-admin env key cannot issue tokens.
    forbidden = client.post(
        "/v1/admin/password-reset-token",
        json={"email": "reset@example.com"},
        headers={"X-API-Key": USER_KEY_ENV},
    )
    assert forbidden.status_code == 403
    # No key at all is rejected by the middleware.
    assert (
        client.post(
            "/v1/admin/password-reset-token", json={"email": "reset@example.com"}
        ).status_code
        == 401
    )

    issued = client.post(
        "/v1/admin/password-reset-token",
        json={"email": "reset@example.com"},
        headers={"X-API-Key": ADMIN_KEY},
    )
    assert issued.status_code == 200, issued.text
    token = issued.json()["reset_token"]

    bad = client.post(
        "/v1/auth/password-reset/confirm",
        json={"email": "reset@example.com", "token": "x" * 32, "new_password": NEW_PASSWORD},
    )
    assert bad.status_code == 400

    done = client.post(
        "/v1/auth/password-reset/confirm",
        json={"email": "reset@example.com", "token": token, "new_password": NEW_PASSWORD},
    )
    assert done.status_code == 200
    # Token is single-use.
    replay = client.post(
        "/v1/auth/password-reset/confirm",
        json={"email": "reset@example.com", "token": token, "new_password": NEW_PASSWORD},
    )
    assert replay.status_code == 400
    # Old password fails, new password works.
    assert (
        client.post(
            "/v1/auth/login", json={"email": "reset@example.com", "password": PASSWORD}
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/v1/auth/login", json={"email": "reset@example.com", "password": NEW_PASSWORD}
        ).status_code
        == 200
    )


def test_user_store_survives_restart_with_database(tmp_path: Path) -> None:
    """Accounts persist in the database backend (simulated restart)."""
    pytest.importorskip("aiosqlite")
    from apps.api.core import persistence

    url = f"sqlite+aiosqlite:///{tmp_path / 'users.db'}"
    user = persistence.UserRecord(
        id="u-1",
        email="persist@example.com",
        password_hash=auth.hash_password(PASSWORD),
        tier="trial",
        created_at="2026-12-04T00:00:00+00:00",
        is_active=True,
    )
    first = persistence.DatabaseBackend(url)
    try:
        assert first.create_user(user)
        assert not first.create_user(user)  # duplicate email rejected
        raw, key_hash, key_id = auth.generate_user_api_key("persist")
        first.save_user_key(
            persistence.UserKeyRecord(
                key_hash=key_hash,
                key_id=key_id,
                user_id="u-1",
                label="persist",
                created_at="2026-12-04T00:00:00+00:00",
                revoked_at=None,
            )
        )
    finally:
        first.close()

    second = persistence.DatabaseBackend(url)
    try:
        loaded = second.get_user_by_email("persist@example.com")
        assert loaded is not None and loaded.id == "u-1"
        assert auth.verify_password(PASSWORD, loaded.password_hash)
        found = second.get_user_key_by_hash(key_hash)
        assert found is not None and not found.revoked
        assert second.revoke_user_key("u-1", key_id)
        reloaded = second.get_user_key_by_hash(key_hash)
        assert reloaded is not None and reloaded.revoked
    finally:
        second.close()
