"""Audit fix pass (2026-12-04): H-1, H-2, M-1, M-5.

Covers:
- H-1: production refuses to boot with the placeholder/short
  SECRET_KEY; development and strong-secret production boot fine;
- H-2: per-tier repo limits enforced on public ingest AND the
  GitHub-connect ingest, per-key isolation preserved, re-ingest is a
  refresh; per-tier API-key limits on key creation (revoked keys do
  not count, upgrades raise the cap);
- M-1: trial accounts expire 14 days after registration in the quota
  path (search/generate/agent), upgrades un-expire, env keys and
  fresh trials are unaffected, /v1/auth/me reports days remaining;
- M-5: OAuth state is bound to the initiating browser via cookie —
  a state replayed without/with the wrong cookie fails.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from apps.api.core import customer_repos, github_connect, oauth, quota
from apps.api.core.config import DEFAULT_SECRET_KEY, production_secret_error, settings
from apps.api.core.persistence import GitHubConnectionRecord, UserRecord
from apps.api.core.security import hash_api_key, key_id_for_hash
from apps.api.main import create_app
from fastapi.testclient import TestClient

ENV_KEY = "am_env_test-key"
USER_KEY_ENV = "am_spare_test-key"  # only present so API-key auth is enabled
HASHES = f"{hash_api_key(ENV_KEY)},{hash_api_key(USER_KEY_ENV)}"
ENV_KEY_ID = key_id_for_hash(hash_api_key(ENV_KEY))
PUBLIC = ["93.184.216.34"]
PASSWORD = "correct-horse-9"


def _public_resolver(_host: str) -> list[str]:
    return PUBLIC


def _fake_clone(url: str, dest: Path, _timeout: int, **_kwargs: Any) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    name = Path(url).stem.replace("-", "_")
    (dest / f"{name}.py").write_text(f"def {name}_fn():\n    return 1\n", encoding="utf-8")


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setattr(settings, "api_key_hashes", HASHES)
    monkeypatch.setattr(settings, "api_key_tiers", "")
    monkeypatch.setattr(settings, "customer_workspace_root", str(tmp_path / "ws"))
    monkeypatch.setattr(customer_repos, "clone_repo", _fake_clone)
    monkeypatch.setattr(customer_repos, "_default_resolver", _public_resolver)
    return TestClient(create_app(), follow_redirects=False)


def _register(client: TestClient, email: str) -> dict[str, Any]:
    response = client.post("/v1/auth/register", json={"email": email, "password": PASSWORD})
    assert response.status_code == 201, response.text
    return response.json()


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _age_user(client: TestClient, user_id: str, *, days: float) -> None:
    """Rewrite a test user's created_at (in-memory backend surgery)."""
    store = client.app.state.user_store
    user = store.get_user_by_id(user_id)
    assert user is not None
    aged = dataclasses.replace(
        user, created_at=(datetime.now(UTC) - timedelta(days=days)).isoformat()
    )
    store.backend._users[user_id] = aged  # test-only: in-memory backend


# --- H-1: production secret guard --------------------------------------------


def test_production_secret_error_cases() -> None:
    assert production_secret_error("") is not None
    assert production_secret_error(DEFAULT_SECRET_KEY) is not None
    assert production_secret_error("x" * 31) is not None
    assert production_secret_error("x" * 32) is None
    assert production_secret_error("a-long-random-production-secret-value") is None


def test_production_boot_refused_with_default_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "app_env", "production")
    monkeypatch.setattr(settings, "secret_key", DEFAULT_SECRET_KEY)
    with pytest.raises(RuntimeError, match="Refusing to start in production"):
        create_app()


def test_production_boot_refused_with_short_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "app_env", "production")
    monkeypatch.setattr(settings, "secret_key", "too-short")
    with pytest.raises(RuntimeError, match="Refusing to start in production"):
        create_app()


def test_production_boot_ok_with_strong_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "app_env", "production")
    monkeypatch.setattr(settings, "secret_key", "prod-secret-" + "x" * 40)
    assert create_app() is not None


def test_development_boot_ok_with_default_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "app_env", "development")
    monkeypatch.setattr(settings, "secret_key", DEFAULT_SECRET_KEY)
    assert create_app() is not None


# --- H-2: repo limits ----------------------------------------------------------


def test_repo_limit_enforced_for_env_key_trial(client: TestClient) -> None:
    headers = {"X-API-Key": ENV_KEY}
    first = client.post(
        "/v1/repos/ingest", json={"git_url": "https://github.com/acme/alpha.git"}, headers=headers
    )
    assert first.status_code == 200, first.text

    blocked = client.post(
        "/v1/repos/ingest", json={"git_url": "https://github.com/acme/beta.git"}, headers=headers
    )
    assert blocked.status_code == 429
    detail = blocked.json()["detail"]
    assert detail["error"] == "repo_limit_exceeded"
    assert detail["tier"] == "trial"
    assert detail["used"] == 1
    assert detail["limit"] == 1

    # Re-ingesting the same repo is a refresh, not a new repo.
    again = client.post(
        "/v1/repos/ingest", json={"git_url": "https://github.com/acme/alpha.git"}, headers=headers
    )
    assert again.status_code == 200


def test_repo_limit_is_per_key(client: TestClient) -> None:
    headers_a = {"X-API-Key": ENV_KEY}
    headers_b = {"X-API-Key": USER_KEY_ENV}
    assert (
        client.post(
            "/v1/repos/ingest",
            json={"git_url": "https://github.com/acme/alpha.git"},
            headers=headers_a,
        ).status_code
        == 200
    )
    # Key B has its own bucket and can ingest the repo key A could not add.
    assert (
        client.post(
            "/v1/repos/ingest",
            json={"git_url": "https://github.com/acme/beta.git"},
            headers=headers_b,
        ).status_code
        == 200
    )


def test_repo_limit_pro_tier_allows_five(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "api_key_tiers", f"{ENV_KEY_ID}:pro")
    headers = {"X-API-Key": ENV_KEY}
    for n in range(5):
        r = client.post(
            "/v1/repos/ingest",
            json={"git_url": f"https://github.com/acme/repo{n}.git"},
            headers=headers,
        )
        assert r.status_code == 200, r.text
    sixth = client.post(
        "/v1/repos/ingest", json={"git_url": "https://github.com/acme/repo5.git"}, headers=headers
    )
    assert sixth.status_code == 429
    assert sixth.json()["detail"]["limit"] == 5


def test_repo_limit_applies_to_user_keys(client: TestClient) -> None:
    account = _register(client, "repos@example.com")
    created = client.post(
        "/v1/auth/keys", json={"label": "k"}, headers=_bearer(account["access_token"])
    )
    assert created.status_code == 201
    headers = {"X-API-Key": created.json()["api_key"]}
    assert (
        client.post(
            "/v1/repos/ingest",
            json={"git_url": "https://github.com/acme/alpha.git"},
            headers=headers,
        ).status_code
        == 200
    )
    blocked = client.post(
        "/v1/repos/ingest", json={"git_url": "https://github.com/acme/beta.git"}, headers=headers
    )
    assert blocked.status_code == 429
    assert blocked.json()["detail"]["error"] == "repo_limit_exceeded"


def test_repo_limit_applies_to_github_connect_ingest(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "github_connect_client_id", "connect-id")
    monkeypatch.setattr(settings, "github_connect_client_secret", "connect-secret")
    account = _register(client, "gh@example.com")
    token = account["access_token"]
    created = client.post("/v1/auth/keys", json={"label": "k"}, headers=_bearer(token))
    raw_key = created.json()["api_key"]
    key_id = created.json()["key_id"]

    store = client.app.state.user_store
    store.save_github_connection(
        GitHubConnectionRecord(
            user_id=account["user"]["id"],
            github_login="gh-user",
            access_token="gho_test",
            scope="repo",
            connected_at=datetime.now(UTC).isoformat(),
        )
    )
    monkeypatch.setattr(
        github_connect,
        "fetch_repo",
        lambda _token, _name: {
            "clone_url": "https://github.com/acme/beta.git",
            "private": False,
        },
    )
    # The key's bucket already holds its trial allowance of one repo.
    client.app.state.customer_repos = {key_id: {"existingrepo0001": object()}}

    blocked = client.post(
        "/v1/auth/github/repos/ingest",
        json={"full_name": "acme/beta"},
        headers={**_bearer(token), "X-API-Key": raw_key},
    )
    assert blocked.status_code == 429
    assert blocked.json()["detail"]["error"] == "repo_limit_exceeded"

    # With the bucket empty the same ingest succeeds.
    client.app.state.customer_repos = {}
    ok = client.post(
        "/v1/auth/github/repos/ingest",
        json={"full_name": "acme/beta"},
        headers={**_bearer(token), "X-API-Key": raw_key},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["repo_id"]


# --- H-2: API-key limits -------------------------------------------------------


def test_api_key_limit_trial_and_upgrade(client: TestClient) -> None:
    account = _register(client, "keys@example.com")
    token = account["access_token"]

    first = client.post("/v1/auth/keys", json={"label": "one"}, headers=_bearer(token))
    assert first.status_code == 201

    blocked = client.post("/v1/auth/keys", json={"label": "two"}, headers=_bearer(token))
    assert blocked.status_code == 429
    detail = blocked.json()["detail"]
    assert detail["error"] == "api_key_limit_exceeded"
    assert detail["limit"] == 1

    # Revoking frees the slot (revoked keys never count).
    assert (
        client.delete(f"/v1/auth/keys/{first.json()['key_id']}", headers=_bearer(token)).status_code
        == 200
    )
    second = client.post("/v1/auth/keys", json={"label": "two"}, headers=_bearer(token))
    assert second.status_code == 201

    # Upgrading to pro raises the cap to 3 active keys.
    store = client.app.state.user_store
    assert store.update_user_tier(account["user"]["id"], "pro")
    assert (
        client.post("/v1/auth/keys", json={"label": "p2"}, headers=_bearer(token)).status_code
        == 201
    )
    assert (
        client.post("/v1/auth/keys", json={"label": "p3"}, headers=_bearer(token)).status_code
        == 201
    )
    fourth = client.post("/v1/auth/keys", json={"label": "p4"}, headers=_bearer(token))
    assert fourth.status_code == 429
    assert fourth.json()["detail"]["limit"] == 3


# --- M-1: trial expiry ---------------------------------------------------------


def _trial_user(created_days_ago: float, tier: str = "trial") -> UserRecord:
    return UserRecord(
        id="u-1",
        email="t@example.com",
        password_hash="x",
        tier=tier,
        created_at=(datetime.now(UTC) - timedelta(days=created_days_ago)).isoformat(),
        is_active=True,
    )


def test_trial_expiry_math() -> None:
    assert quota.trial_expired(_trial_user(0)) is False
    assert quota.trial_days_remaining(_trial_user(0)) == 14
    assert quota.trial_expired(_trial_user(13)) is False
    assert quota.trial_days_remaining(_trial_user(13)) == 1
    assert quota.trial_expired(_trial_user(14.5)) is True
    assert quota.trial_days_remaining(_trial_user(14.5)) == 0
    # Paid tiers never expire, however old the account.
    assert quota.trial_expired(_trial_user(365, tier="starter")) is False
    assert quota.trial_status_for_user(_trial_user(365, tier="starter")) == (None, None)


def test_trial_window_is_configurable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "trial_duration_days", 7)
    assert quota.trial_expired(_trial_user(8)) is True
    assert quota.trial_expired(_trial_user(6)) is False


def test_expired_trial_key_blocked_in_quota_path(client: TestClient) -> None:
    account = _register(client, "aged@example.com")
    token = account["access_token"]
    created = client.post("/v1/auth/keys", json={"label": "k"}, headers=_bearer(token))
    headers = {"X-API-Key": created.json()["api_key"]}

    # Fresh trial: quota passes, the unknown repo 404s as usual.
    fresh = client.get("/v1/search", params={"q": "x", "repo_id": "deadbeef"}, headers=headers)
    assert fresh.status_code == 404

    # Give the account a real repo and a stub external backend so the
    # agent route reaches its quota check (it 404s unknown repos and
    # 503s without a provider before ever checking quota).
    ingested = client.post(
        "/v1/repos/ingest", json={"git_url": "https://github.com/acme/alpha.git"}, headers=headers
    )
    assert ingested.status_code == 200, ingested.text
    repo_id = ingested.json()["repo_id"]
    client.app.state.external_backend = object()

    _age_user(client, account["user"]["id"], days=15)

    for response in (
        client.get("/v1/search", params={"q": "x", "repo_id": "deadbeef"}, headers=headers),
        client.post("/v1/agent/run", json={"repo_id": repo_id, "task": "do x"}, headers=headers),
    ):
        assert response.status_code == 429, response.text
        detail = response.json()["detail"]
        assert detail["error"] == "trial_expired"
        assert detail["trial_duration_days"] == 14

    # /v1/auth/me reports the spent trial.
    me = client.get("/v1/auth/me", headers=_bearer(token))
    assert me.status_code == 200
    assert me.json()["trial_days_remaining"] == 0
    assert me.json()["trial_ends_at"] is not None

    # Upgrading un-expires the account immediately.
    store = client.app.state.user_store
    assert store.update_user_tier(account["user"]["id"], "starter")
    after = client.get("/v1/search", params={"q": "x", "repo_id": "deadbeef"}, headers=headers)
    assert after.status_code == 404
    me = client.get("/v1/auth/me", headers=_bearer(token))
    assert me.json()["trial_days_remaining"] is None


def test_env_keys_are_never_trial_expired(client: TestClient) -> None:
    # Env keys resolve to the trial tier by default but have no account,
    # so there is nothing to expire: quota passes and the repo 404s.
    response = client.get(
        "/v1/search",
        params={"q": "x", "repo_id": "deadbeef"},
        headers={"X-API-Key": ENV_KEY},
    )
    assert response.status_code == 404


# --- M-5: OAuth state cookie binding -------------------------------------------


def _enable_google(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "google_client_id", "google-client-id")
    monkeypatch.setattr(settings, "google_client_secret", "google-secret")
    monkeypatch.setattr(oauth, "exchange_code", lambda provider, code: {"access_token": "tok"})
    monkeypatch.setattr(
        oauth, "fetch_profile", lambda provider, tokens: oauth.Profile("g-1", "a@example.com", True)
    )


def test_oauth_start_sets_binding_cookie(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_google(monkeypatch)
    response = client.get("/v1/auth/oauth/google/start")
    assert response.status_code == 302
    cookie = response.headers.get("set-cookie", "")
    assert "am_oauth_state=" in cookie
    assert "HttpOnly" in cookie
    assert "SameSite=lax" in cookie


def test_oauth_callback_without_cookie_fails(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_google(monkeypatch)
    start = client.get("/v1/auth/oauth/google/start")
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    # A different browser (no cookie jar) replaying the state must fail.
    stranger = TestClient(client.app, follow_redirects=False)
    response = stranger.get(f"/v1/auth/oauth/google/callback?code=abc&state={state}")
    assert "oauth_error=state" in response.headers["location"]
    assert "am_token" not in response.headers["location"]


def test_oauth_callback_with_wrong_cookie_fails(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_google(monkeypatch)
    start = client.get("/v1/auth/oauth/google/start")
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    client.cookies.clear()
    client.cookies.set("am_oauth_state", "not-the-nonce", path="/v1/auth/oauth")
    response = client.get(f"/v1/auth/oauth/google/callback?code=abc&state={state}")
    assert "oauth_error=state" in response.headers["location"]


def test_oauth_callback_with_matching_cookie_succeeds(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_google(monkeypatch)
    start = client.get("/v1/auth/oauth/google/start")
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    response = client.get(f"/v1/auth/oauth/google/callback?code=abc&state={state}")
    fragment_marker = "#am_" + "token="
    assert fragment_marker in response.headers["location"]
