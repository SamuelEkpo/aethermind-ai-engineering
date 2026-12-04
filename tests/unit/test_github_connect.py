"""Connect-GitHub: OAuth repo access, token hygiene, ingest isolation.

GitHub's API is faked two ways: core functions take an injectable
httpx client (MockTransport), and route tests monkeypatch the core
functions — the same substitution style as the customer-repos tests.
No real token ever exists here; the fake token is a marker string the
tests assert never leaks into any response.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from apps.api.core import customer_repos, github_connect
from apps.api.core.config import settings
from apps.api.core.security import hash_api_key
from apps.api.main import create_app
from fastapi.testclient import TestClient

ENV_KEY = "am_env_test-key"
HASHES = hash_api_key(ENV_KEY)
FAKE_TOKEN = "gho_FAKE_TOKEN_DO_NOT_LEAK"
PASSWORD = "correct horse battery"


# ---------------------------------------------------------------------------
# Core: state + API via MockTransport
# ---------------------------------------------------------------------------


def test_state_roundtrip_and_tamper() -> None:
    token = github_connect.make_state("user-123")
    assert github_connect.parse_state(token) == "user-123"
    with pytest.raises(github_connect.GitHubConnectError):
        github_connect.parse_state(token + "x")


def _github_client() -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {FAKE_TOKEN}"
        if request.url.path == "/user":
            return httpx.Response(200, json={"login": "octocat"})
        if request.url.path == "/user/repos":
            return httpx.Response(
                200,
                json=[
                    {
                        "full_name": "octocat/secret-app",
                        "name": "secret-app",
                        "private": True,
                        "language": "Python",
                        "clone_url": "https://github.com/octocat/secret-app.git",
                        "updated_at": "2026-12-01T00:00:00Z",
                    },
                    {
                        "full_name": "octocat/public-app",
                        "name": "public-app",
                        "private": False,
                        "language": None,
                        "clone_url": "https://github.com/octocat/public-app.git",
                        "updated_at": "2026-11-01T00:00:00Z",
                    },
                ],
            )
        if request.url.path == "/repos/octocat/secret-app":
            return httpx.Response(
                200,
                json={
                    "full_name": "octocat/secret-app",
                    "private": True,
                    "clone_url": "https://github.com/octocat/secret-app.git",
                },
            )
        return httpx.Response(404, json={})

    return httpx.Client(transport=httpx.MockTransport(handler), base_url="https://api.github.com")


def test_core_list_repos_and_fetch() -> None:
    client = _github_client()
    assert github_connect.fetch_login(FAKE_TOKEN, client=client) == "octocat"
    repos = github_connect.list_repos(FAKE_TOKEN, client=client)
    assert [r["full_name"] for r in repos] == ["octocat/secret-app", "octocat/public-app"]
    assert repos[0]["private"] is True
    info = github_connect.fetch_repo(FAKE_TOKEN, "octocat/secret-app", client=client)
    assert info["clone_url"].endswith("secret-app.git")


def test_github_auth_env_keeps_token_out_of_url_and_argv() -> None:
    env = customer_repos.github_auth_env(FAKE_TOKEN)
    joined = " ".join(env.values())
    assert FAKE_TOKEN not in joined  # only base64 of x-access-token:TOKEN travels
    assert env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraheader"


def test_validate_github_url() -> None:
    ok = "https://github.com/octocat/secret-app.git"
    assert customer_repos.validate_github_url(ok) == ok
    for bad in (
        "https://gitlab.com/octocat/app.git",
        "http://github.com/octocat/app.git",
        "https://user:pass@github.com/octocat/app.git",
        "https://github.com/octocat",
    ):
        with pytest.raises(customer_repos.IngestError):
            customer_repos.validate_github_url(bad)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


def _fake_clone(url: str, dest: Path, _timeout: int, env_extra: dict | None = None) -> None:
    assert env_extra is not None and "GIT_CONFIG_COUNT" in env_extra  # authed channel used
    dest.mkdir(parents=True)
    (dest / "secret.py").write_text("def hidden_zebra():\n    return 7\n", encoding="utf-8")


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setattr(settings, "api_key_hashes", HASHES)
    monkeypatch.setattr(settings, "customer_workspace_root", str(tmp_path / "ws"))
    monkeypatch.setattr(settings, "github_connect_client_id", "connect-client-id")
    monkeypatch.setattr(settings, "github_connect_client_secret", "connect-secret")
    monkeypatch.setattr(customer_repos, "clone_repo", _fake_clone)
    monkeypatch.setattr(
        github_connect,
        "exchange_code",
        lambda code, **_: {"access_token": FAKE_TOKEN, "scope": "repo"},
    )
    monkeypatch.setattr(github_connect, "fetch_login", lambda token, **_: "octocat")
    monkeypatch.setattr(
        github_connect,
        "list_repos",
        lambda token, **_: [
            {
                "full_name": "octocat/secret-app",
                "name": "secret-app",
                "private": True,
                "language": "Python",
                "clone_url": "https://github.com/octocat/secret-app.git",
                "updated_at": "2026-12-01T00:00:00Z",
            }
        ],
    )
    monkeypatch.setattr(
        github_connect,
        "fetch_repo",
        lambda token, full_name, **_: {
            "full_name": full_name,
            "private": True,
            "clone_url": "https://github.com/octocat/secret-app.git",
        },
    )
    return TestClient(create_app())


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _register(client: TestClient, email: str) -> dict[str, Any]:
    response = client.post("/v1/auth/register", json={"email": email, "password": PASSWORD})
    assert response.status_code == 201, response.text
    return response.json()


def _connect(client: TestClient, token: str) -> None:
    start = client.post("/v1/auth/github/connect/start", headers=_bearer(token))
    assert start.status_code == 200, start.text
    url = start.json()["authorize_url"]
    assert "client_id=connect-client-id" in url and "scope=repo" in url
    state = url.rsplit("state=", 1)[-1]
    callback = client.get(
        "/v1/auth/github/connect/callback",
        params={"code": "fake-code", "state": state},
        follow_redirects=False,
    )
    assert callback.status_code == 302
    assert callback.headers["location"].endswith("dashboard.html#github=connected")


def test_connect_flow_status_and_token_never_returned(client: TestClient) -> None:
    body = _register(client, "ada@example.com")
    token = body["access_token"]
    before = client.get("/v1/auth/github/status", headers=_bearer(token))
    assert before.json() == {"enabled": True, "connected": False, "github_login": None}

    _connect(client, token)
    after = client.get("/v1/auth/github/status", headers=_bearer(token))
    assert after.json()["connected"] is True
    assert after.json()["github_login"] == "octocat"
    assert FAKE_TOKEN not in after.text

    repos = client.get("/v1/auth/github/repos", headers=_bearer(token))
    assert repos.status_code == 200
    assert repos.json()["repos"][0]["full_name"] == "octocat/secret-app"
    assert FAKE_TOKEN not in repos.text

    disconnect = client.request("DELETE", "/v1/auth/github/connect", headers=_bearer(token))
    assert disconnect.status_code == 200
    gone = client.get("/v1/auth/github/status", headers=_bearer(token))
    assert gone.json()["connected"] is False


def test_github_ingest_lands_in_own_key_bucket(client: TestClient) -> None:
    body = _register(client, "ada@example.com")
    token = body["access_token"]
    _connect(client, token)
    key = client.post("/v1/auth/keys", json={"label": "main"}, headers=_bearer(token))
    assert key.status_code == 201, key.text
    raw_key = key.json()["api_key"]

    ingest = client.post(
        "/v1/auth/github/repos/ingest",
        json={"full_name": "octocat/secret-app"},
        headers={**_bearer(token), "X-API-Key": raw_key},
    )
    assert ingest.status_code == 200, ingest.text
    assert ingest.json()["private"] is True
    repo_id = ingest.json()["repo_id"]
    # The stored registry URL carries no credential material.
    assert FAKE_TOKEN not in ingest.text
    assert ingest.json()["git_url"] == "https://github.com/octocat/secret-app.git"

    listed = client.get("/v1/repos", headers={"X-API-Key": raw_key})
    assert [r["repo_id"] for r in listed.json()["repos"]] == [repo_id]
    found = client.get(
        "/v1/search",
        params={"q": "hidden_zebra", "repo_id": repo_id},
        headers={"X-API-Key": raw_key},
    )
    assert found.status_code == 200 and found.json()["hits"]


def test_github_ingest_rejects_foreign_api_key(client: TestClient) -> None:
    ada = _register(client, "ada@example.com")
    _connect(client, ada["access_token"])
    other = _register(client, "grace@example.com")
    other_key = client.post(
        "/v1/auth/keys", json={"label": "x"}, headers=_bearer(other["access_token"])
    ).json()["api_key"]
    response = client.post(
        "/v1/auth/github/repos/ingest",
        json={"full_name": "octocat/secret-app"},
        headers={**_bearer(ada["access_token"]), "X-API-Key": other_key},
    )
    assert response.status_code == 403


def test_repos_requires_connection(client: TestClient) -> None:
    body = _register(client, "ada@example.com")
    response = client.get("/v1/auth/github/repos", headers=_bearer(body["access_token"]))
    assert response.status_code == 409


def test_connect_not_configured(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(settings, "api_key_hashes", HASHES)
    monkeypatch.setattr(settings, "customer_workspace_root", str(tmp_path / "ws"))
    monkeypatch.setattr(settings, "github_connect_client_id", "")
    monkeypatch.setattr(settings, "github_connect_client_secret", "")
    plain = TestClient(create_app())
    body = _register(plain, "ada@example.com")
    start = plain.post("/v1/auth/github/connect/start", headers=_bearer(body["access_token"]))
    assert start.status_code == 503
    status = plain.get("/v1/auth/github/status", headers=_bearer(body["access_token"]))
    assert status.json()["enabled"] is False
