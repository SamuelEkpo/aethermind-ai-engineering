"""Launch essentials: password change, session invalidation, TOTP 2FA,
account deletion with data cleanup, and quota response headers.

Covered:
- change password verifies the current password, invalidates other
  sessions, and returns a fresh working token;
- logout-all kills previously issued tokens (an old-iat token dies,
  a fresh login works);
- TOTP enrolment (setup -> confirm -> recovery codes shown once),
  the login challenge flow, replay protection, single-use recovery
  codes, and password+code disable;
- DELETE /v1/auth/me removes the user, their keys, repos and usage —
  the deleted key stops working everywhere;
- X-Quota-* headers ride on /v1/usage and /v1/search, computed from
  the real counters, with limit headers omitted for unlimited tiers.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import jwt
import pytest
from apps.api.core import customer_repos, totp
from apps.api.core.config import settings
from apps.api.core.security import hash_api_key, key_id_for_hash
from apps.api.main import create_app
from fastapi.testclient import TestClient

ADMIN_KEY = "am_admin_test-key"
HASHES = hash_api_key(ADMIN_KEY)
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


def _register(client: TestClient, email: str) -> dict[str, Any]:
    response = client.post("/v1/auth/register", json={"email": email, "password": PASSWORD})
    assert response.status_code == 201, response.text
    return response.json()


def _login(client: TestClient, email: str, password: str = PASSWORD) -> Any:
    return client.post("/v1/auth/login", json={"email": email, "password": password})


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _make_key(client: TestClient, token: str) -> dict[str, Any]:
    response = client.post("/v1/auth/keys", json={"label": "main"}, headers=_bearer(token))
    assert response.status_code == 201, response.text
    return response.json()


def _old_token(user_id: str, email: str) -> str:
    """A correctly-signed session token issued an hour ago."""
    now = datetime.now(UTC)
    payload = {
        "sub": user_id,
        "email": email,
        "type": "access",
        "iat": now - timedelta(hours=1),
        "exp": now + timedelta(minutes=30),
    }
    return jwt.encode(payload, settings.secret_key, algorithm="HS256")


# --- change password + session invalidation ------------------------------------


def test_change_password_flow(client: TestClient) -> None:
    body = _register(client, "chg@example.com")
    token = body["access_token"]
    wrong = client.post(
        "/v1/auth/change-password",
        json={"current_password": "not the password", "new_password": NEW_PASSWORD},
        headers=_bearer(token),
    )
    assert wrong.status_code == 401

    changed = client.post(
        "/v1/auth/change-password",
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
        headers=_bearer(token),
    )
    assert changed.status_code == 200, changed.text
    new_token = changed.json()["access_token"]
    assert new_token and new_token != token
    # The fresh token works; logging in needs the new password now.
    assert client.get("/v1/auth/me", headers=_bearer(new_token)).status_code == 200
    assert _login(client, "chg@example.com", PASSWORD).status_code == 401
    assert _login(client, "chg@example.com", NEW_PASSWORD).status_code == 200


def test_logout_all_kills_old_tokens(client: TestClient) -> None:
    body = _register(client, "all@example.com")
    user_id = body["user"]["id"]
    old = _old_token(user_id, "all@example.com")
    assert client.get("/v1/auth/me", headers=_bearer(old)).status_code == 200

    response = client.post("/v1/auth/logout-all", headers=_bearer(body["access_token"]))
    assert response.status_code == 200
    assert client.get("/v1/auth/me", headers=_bearer(old)).status_code == 401
    # A fresh login afterwards works fine.
    fresh = _login(client, "all@example.com")
    assert fresh.status_code == 200
    me = client.get("/v1/auth/me", headers=_bearer(fresh.json()["access_token"]))
    assert me.status_code == 200


# --- TOTP two-factor -------------------------------------------------------------


def _enrol_totp(client: TestClient, token: str) -> tuple[str, list[str]]:
    setup = client.post("/v1/auth/2fa/setup", headers=_bearer(token))
    assert setup.status_code == 200, setup.text
    secret = setup.json()["secret"]
    assert setup.json()["otpauth_uri"].startswith("otpauth://totp/")
    confirm = client.post(
        "/v1/auth/2fa/confirm",
        json={"code": totp.current_code(secret)},
        headers=_bearer(token),
    )
    assert confirm.status_code == 200, confirm.text
    codes = confirm.json()["recovery_codes"]
    assert len(codes) == 8
    return secret, codes


def test_totp_enrolment_and_challenge_login(client: TestClient) -> None:
    body = _register(client, "totp@example.com")
    token = body["access_token"]
    assert client.get("/v1/auth/2fa", headers=_bearer(token)).json() == {"enabled": False}

    # Confirming with a wrong code fails before enrolment completes.
    setup = client.post("/v1/auth/2fa/setup", headers=_bearer(token))
    bad = client.post("/v1/auth/2fa/confirm", json={"code": "000000"}, headers=_bearer(token))
    assert bad.status_code == 401
    secret = setup.json()["secret"]
    confirm = client.post(
        "/v1/auth/2fa/confirm",
        json={"code": totp.current_code(secret)},
        headers=_bearer(token),
    )
    assert confirm.status_code == 200
    assert client.get("/v1/auth/2fa", headers=_bearer(token)).json() == {"enabled": True}

    # Login now stops at the challenge: no access token is issued yet.
    challenge = _login(client, "totp@example.com")
    assert challenge.status_code == 200
    payload = challenge.json()
    assert payload["requires_totp"] is True
    assert payload["access_token"] is None
    challenge_token = payload["challenge_token"]

    wrong = client.post(
        "/v1/auth/login/totp",
        json={"challenge_token": challenge_token, "code": "000000"},
    )
    assert wrong.status_code == 401

    # The code that confirmed enrolment is from an accepted step — it
    # must NOT replay here. Use the next step's code.
    next_code = totp.current_code(secret, at=time.time() + 30)
    done = client.post(
        "/v1/auth/login/totp",
        json={"challenge_token": challenge_token, "code": next_code},
    )
    assert done.status_code == 200, done.text
    session = done.json()["access_token"]
    assert client.get("/v1/auth/me", headers=_bearer(session)).status_code == 200

    # Replaying that same code against a fresh challenge fails.
    challenge2 = _login(client, "totp@example.com").json()
    replay = client.post(
        "/v1/auth/login/totp",
        json={"challenge_token": challenge2["challenge_token"], "code": next_code},
    )
    assert replay.status_code == 401


def test_totp_recovery_code_is_single_use(client: TestClient) -> None:
    body = _register(client, "rec@example.com")
    _secret, codes = _enrol_totp(client, body["access_token"])

    challenge = _login(client, "rec@example.com").json()
    used = client.post(
        "/v1/auth/login/totp",
        json={"challenge_token": challenge["challenge_token"], "code": codes[0]},
    )
    assert used.status_code == 200

    challenge2 = _login(client, "rec@example.com").json()
    reused = client.post(
        "/v1/auth/login/totp",
        json={"challenge_token": challenge2["challenge_token"], "code": codes[0]},
    )
    assert reused.status_code == 401
    # A different recovery code still works.
    challenge3 = _login(client, "rec@example.com").json()
    other = client.post(
        "/v1/auth/login/totp",
        json={"challenge_token": challenge3["challenge_token"], "code": codes[1]},
    )
    assert other.status_code == 200


def test_totp_disable_requires_password_and_code(client: TestClient) -> None:
    body = _register(client, "dis@example.com")
    token = body["access_token"]
    secret, codes = _enrol_totp(client, token)

    wrong_pw = client.post(
        "/v1/auth/2fa/disable",
        json={"password": "nope-nope-nope", "code": totp.current_code(secret, at=time.time() + 30)},
        headers=_bearer(token),
    )
    assert wrong_pw.status_code == 401

    # Correct password + a recovery code (the other accepted proof).
    ok = client.post(
        "/v1/auth/2fa/disable",
        json={"password": PASSWORD, "code": codes[0]},
        headers=_bearer(token),
    )
    assert ok.status_code == 200, ok.text
    assert client.get("/v1/auth/2fa", headers=_bearer(token)).json() == {"enabled": False}
    # Login is back to a single step.
    assert _login(client, "dis@example.com").json()["access_token"]


# --- account deletion --------------------------------------------------------------


def test_delete_account_removes_everything(client: TestClient) -> None:
    body = _register(client, "del@example.com")
    token = body["access_token"]
    key = _make_key(client, token)
    raw_key = key["api_key"]

    ingested = client.post(
        "/v1/repos/ingest",
        json={"git_url": "https://github.com/example/widgets.git"},
        headers={"X-API-Key": raw_key},
    )
    assert ingested.status_code in (200, 201), ingested.text
    assert client.get("/v1/usage", headers={"X-API-Key": raw_key}).status_code == 200

    wrong = client.request(
        "DELETE", "/v1/auth/me", json={"password": "wrong-password"}, headers=_bearer(token)
    )
    assert wrong.status_code == 401

    deleted = client.request(
        "DELETE", "/v1/auth/me", json={"password": PASSWORD}, headers=_bearer(token)
    )
    assert deleted.status_code == 200, deleted.text

    # The account, its session and its key are all gone.
    assert client.get("/v1/auth/me", headers=_bearer(token)).status_code == 401
    assert _login(client, "del@example.com").status_code == 401
    assert client.get("/v1/usage", headers={"X-API-Key": raw_key}).status_code == 401
    search = client.get(
        f"/v1/search?q=alpha_zebra&repo_id={ingested.json()['repo_id']}",
        headers={"X-API-Key": raw_key},
    )
    assert search.status_code == 401
    # The on-disk workspace for the deleted key was removed too.
    workspace = Path(settings.customer_workspace_root) / key["key_id"]
    assert not workspace.exists()


# --- quota headers -------------------------------------------------------------------


def test_quota_headers_on_usage_and_search(client: TestClient) -> None:
    body = _register(client, "hdr@example.com")
    key = _make_key(client, body["access_token"])
    raw_key = key["api_key"]

    usage = client.get("/v1/usage", headers={"X-API-Key": raw_key})
    assert usage.status_code == 200
    assert usage.headers["X-Quota-Tier"] == "trial"
    assert usage.headers["X-Quota-Searches-Limit"] == "200"
    assert usage.headers["X-Quota-Searches-Used"] == "0"

    ingested = client.post(
        "/v1/repos/ingest",
        json={"git_url": "https://github.com/example/widgets.git"},
        headers={"X-API-Key": raw_key},
    )
    repo_id = ingested.json()["repo_id"]
    search = client.get(
        f"/v1/search?q=alpha_zebra&repo_id={repo_id}", headers={"X-API-Key": raw_key}
    )
    assert search.status_code == 200
    assert search.headers["X-Quota-Searches-Used"] == "1"
    assert search.headers["X-Quota-Searches-Remaining"] == "199"

    # Unlimited (admin) tier: used counters are real, limit headers omitted.
    admin_usage = client.get("/v1/usage", headers={"X-API-Key": ADMIN_KEY})
    assert admin_usage.headers["X-Quota-Tier"] == "admin"
    assert "X-Quota-Searches-Limit" not in admin_usage.headers
