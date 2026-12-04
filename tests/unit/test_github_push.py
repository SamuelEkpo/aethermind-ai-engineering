"""Agent push-back to GitHub (opt-in pull requests).

Two layers, both fully faked — no network, no real token:

- core tests drive apps.api.core.github_push against an httpx
  MockTransport that plays the GitHub git-data API and records every
  request, so payload shapes (blobs, tree, commit parents, PR) are
  asserted exactly;
- route tests run the whole flow (register → connect GitHub →
  ingest via Connect → agent run) with the connect core functions
  monkeypatched as in test_github_connect.py, the agent's model
  backend faked as in test_agent.py, and the push module's client
  pointed at the same fake GitHub.

The fake token is a marker string asserted to never appear in any
response, PR payload, or audit record.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from apps.api.core import customer_repos, github_connect, github_push
from apps.api.core.config import settings
from apps.api.core.security import hash_api_key
from apps.api.main import create_app
from fastapi.testclient import TestClient

ENV_KEY = "am_env_test-key"
HASHES = hash_api_key(ENV_KEY)
FAKE_TOKEN = "gho_FAKE_TOKEN_DO_NOT_LEAK"
PASSWORD = "correct horse battery"

APP_PY = 'def signup(name):\n    return {"name": name}\n'
VALID_DIFF = """--- a/app.py
+++ b/app.py
@@ -1,2 +1,4 @@
 def signup(name):
+    if not name:
+        raise ValueError("name required")
     return {"name": name}
"""
PATCHED_APP_PY = (
    'def signup(name):\n    if not name:\n        raise ValueError("name required")\n'
    '    return {"name": name}\n'
)
PLAN_JSON = (
    '[{"title": "Add input validation to signup", "query": "signup name", "file": "app.py"}]'
)
REVIEW_OK = (
    '{"summary": "The patch is correct and minimal.", "issues": [], "corrected_patches": []}'
)


# ---------------------------------------------------------------------------
# Fake GitHub git-data API (records requests; configurable refusals)
# ---------------------------------------------------------------------------


class FakeGitHub:
    def __init__(self, *, refuse: dict[str, int] | None = None, existing: set[str] | None = None):
        self.requests: list[tuple[str, str, dict[str, Any] | None]] = []
        self.refuse = refuse or {}  # "METHOD path-prefix" -> status code
        self.branches: set[str] = set(existing or set())
        self.blobs: dict[str, str] = {}
        self._blob_n = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method = request.method
        path = request.url.path
        body = json.loads(request.content) if request.content else None
        self.requests.append((method, path, body))
        assert FAKE_TOKEN not in str(request.url)
        assert request.headers["Authorization"] == f"Bearer {FAKE_TOKEN}"
        for key, status in self.refuse.items():
            verb, prefix = key.split(" ", 1)
            if method == verb and path.startswith(prefix):
                return httpx.Response(status, json={"message": "refused by fake"})
        base = "/repos/octocat/secret-app"
        if method == "GET" and path == base:
            return httpx.Response(200, json={"default_branch": "main"})
        if method == "GET" and path == f"{base}/git/ref/heads/main":
            return httpx.Response(200, json={"object": {"sha": "base-sha"}})
        if method == "GET" and path == f"{base}/git/commits/base-sha":
            return httpx.Response(200, json={"tree": {"sha": "base-tree"}})
        if method == "POST" and path == f"{base}/git/refs":
            ref = str((body or {})["ref"])
            branch = ref.removeprefix("refs/heads/")
            if branch in self.branches:
                return httpx.Response(422, json={"message": "Reference already exists"})
            self.branches.add(branch)
            return httpx.Response(201, json={"ref": ref})
        if method == "POST" and path == f"{base}/git/blobs":
            self._blob_n += 1
            sha = f"blob-{self._blob_n}"
            self.blobs[sha] = base64.b64decode(str((body or {})["content"])).decode()
            return httpx.Response(201, json={"sha": sha})
        if method == "POST" and path == f"{base}/git/trees":
            return httpx.Response(201, json={"sha": "tree-new"})
        if method == "POST" and path == f"{base}/git/commits":
            return httpx.Response(201, json={"sha": "commit-new"})
        if method == "PATCH" and path.startswith(f"{base}/git/refs/heads/"):
            return httpx.Response(200, json={"ref": path})
        if method == "POST" and path == f"{base}/pulls":
            return httpx.Response(
                201,
                json={"html_url": "https://github.com/octocat/secret-app/pull/7", "number": 7},
            )
        return httpx.Response(404, json={"message": f"unhandled {method} {path}"})

    def calls(self, method: str, suffix: str) -> list[dict[str, Any] | None]:
        return [b for m, p, b in self.requests if m == method and p.endswith(suffix)]


def _push_client(fake: FakeGitHub) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(fake), base_url="https://api.github.com")


def _run_push(fake: FakeGitHub, **overrides: Any) -> github_push.PushOutcome:
    kwargs: dict[str, Any] = {
        "full_name": "octocat/secret-app",
        "files": {"app.py": PATCHED_APP_PY},
        "branch_base": "aethermind/agent-abcd1234",
        "title": "[AetherMind Agent] add input validation to the signup handler",
        "body": "## Task\nadd input validation",
        "client": _push_client(fake),
    }
    kwargs.update(overrides)
    return github_push.push_pull_request(FAKE_TOKEN, **kwargs)


# ---------------------------------------------------------------------------
# Core: github_push against the fake API
# ---------------------------------------------------------------------------


def test_push_creates_branch_commit_and_pr_with_right_payloads() -> None:
    fake = FakeGitHub()
    outcome = _run_push(fake)
    assert outcome.status == "created"
    assert outcome.branch == "aethermind/agent-abcd1234"
    assert outcome.pr_url == "https://github.com/octocat/secret-app/pull/7"
    assert outcome.pr_number == 7

    # The blob carries exactly the patched file content.
    assert list(fake.blobs.values()) == [PATCHED_APP_PY]
    # Tree is built on the default branch's tree, one entry for app.py.
    tree_body = fake.calls("POST", "/git/trees")[0]
    assert tree_body is not None
    assert tree_body["base_tree"] == "base-tree"
    assert tree_body["tree"] == [
        {"path": "app.py", "mode": "100644", "type": "blob", "sha": "blob-1"}
    ]
    # Commit parents on the default-branch head; branch ref created
    # from the same sha and updated without force.
    commit_body = fake.calls("POST", "/git/commits")[0]
    assert commit_body is not None and commit_body["parents"] == ["base-sha"]
    ref_body = fake.calls("POST", "/git/refs")[0]
    assert ref_body == {"ref": "refs/heads/aethermind/agent-abcd1234", "sha": "base-sha"}
    patch_body = fake.calls("PATCH", "/git/refs/heads/aethermind/agent-abcd1234")[0]
    assert patch_body == {"sha": "commit-new", "force": False}
    # PR targets the default branch from the new branch.
    pr_body = fake.calls("POST", "/pulls")[0]
    assert pr_body is not None
    assert pr_body["head"] == "aethermind/agent-abcd1234"
    assert pr_body["base"] == "main"
    assert FAKE_TOKEN not in json.dumps(pr_body)


def test_push_branch_collision_gets_suffix() -> None:
    fake = FakeGitHub(existing={"aethermind/agent-abcd1234"})
    outcome = _run_push(fake)
    assert outcome.status == "created"
    assert outcome.branch == "aethermind/agent-abcd1234-2"


def test_push_403_is_failed_with_honest_reason() -> None:
    fake = FakeGitHub(refuse={"POST /repos/octocat/secret-app/git/refs": 403})
    outcome = _run_push(fake)
    assert outcome.status == "failed"
    assert "403" in outcome.reason
    assert "organisation" in outcome.reason  # org-approval possibility is surfaced
    assert fake.calls("POST", "/pulls") == []


def test_push_rejects_unsafe_paths_and_empty_file_sets_without_calls() -> None:
    fake = FakeGitHub()
    bad = _run_push(fake, files={"../evil.py": "x"})
    assert bad.status == "failed" and "unsafe" in bad.reason
    empty = _run_push(fake, files={})
    assert empty.status == "failed"
    assert fake.requests == []


# ---------------------------------------------------------------------------
# Route level: register → connect → ingest via Connect → agent run
# ---------------------------------------------------------------------------


class FakeBackend:
    """The agent's external model, scripted like test_agent.py's fake."""

    def __init__(self, *, act_diff: str | None = VALID_DIFF) -> None:
        self.act_diff = act_diff
        self.calls = 0

    def generate(self, prompt: str, **_: Any) -> dict[str, Any]:
        self.calls += 1
        if "planning stage" in prompt:
            completion = PLAN_JSON
        elif "implementation stage" in prompt:
            completion = (
                f"Adds a guard clause.\n\n```diff\n{self.act_diff}```"
                if self.act_diff is not None
                else "No change needed here."
            )
        elif "self-review stage" in prompt:
            completion = REVIEW_OK
        else:  # pragma: no cover - defensive
            completion = ""
        return {
            "prompt": prompt,
            "text": prompt + completion,
            "completion": completion,
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "total_tokens": 15,
        }

    def info(self) -> dict[str, Any]:
        return {"model": "fake-model", "kind": "openai-compatible"}


def _fake_clone(url: str, dest: Path, _timeout: int, env_extra: dict | None = None) -> None:
    dest.mkdir(parents=True)
    (dest / "app.py").write_text(APP_PY, encoding="utf-8")


@pytest.fixture()
def gh() -> FakeGitHub:
    return FakeGitHub()


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, gh: FakeGitHub) -> TestClient:
    monkeypatch.setattr(settings, "api_key_hashes", HASHES)
    monkeypatch.setattr(settings, "customer_workspace_root", str(tmp_path / "ws"))
    monkeypatch.setattr(settings, "github_connect_client_id", "connect-client-id")
    monkeypatch.setattr(settings, "github_connect_client_secret", "connect-secret")
    monkeypatch.setattr(customer_repos, "clone_repo", _fake_clone)
    monkeypatch.setattr(customer_repos, "_default_resolver", lambda _h: ["93.184.216.34"])
    monkeypatch.setattr(
        github_connect,
        "exchange_code",
        lambda code, **_: {"access_token": FAKE_TOKEN, "scope": "repo"},
    )
    monkeypatch.setattr(github_connect, "fetch_login", lambda token, **_: "octocat")
    monkeypatch.setattr(
        github_connect,
        "fetch_repo",
        lambda token, full_name, **_: {
            "full_name": full_name,
            "private": True,
            "clone_url": "https://github.com/octocat/secret-app.git",
        },
    )
    push_http = _push_client(gh)
    monkeypatch.setattr(github_push, "_client", lambda client=None: push_http)
    return TestClient(create_app())


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _connected_user_key(client: TestClient, email: str = "ada@example.com") -> str:
    body = client.post("/v1/auth/register", json={"email": email, "password": PASSWORD}).json()
    token = body["access_token"]
    start = client.post("/v1/auth/github/connect/start", headers=_bearer(token))
    state = start.json()["authorize_url"].rsplit("state=", 1)[-1]
    callback = client.get(
        "/v1/auth/github/connect/callback",
        params={"code": "fake-code", "state": state},
        follow_redirects=False,
    )
    assert callback.status_code == 302
    key = client.post("/v1/auth/keys", json={"label": "main"}, headers=_bearer(token))
    assert key.status_code == 201, key.text
    return str(key.json()["api_key"])


def _ingest_via_connect(client: TestClient, raw_key: str) -> str:
    body = client.post("/v1/auth/login", json={"email": "ada@example.com", "password": PASSWORD})
    token = body.json()["access_token"]
    ingest = client.post(
        "/v1/auth/github/repos/ingest",
        json={"full_name": "octocat/secret-app"},
        headers={**_bearer(token), "X-API-Key": raw_key},
    )
    assert ingest.status_code == 200, ingest.text
    return str(ingest.json()["repo_id"])


def _run_agent(client: TestClient, raw_key: str, repo_id: str, **extra: Any) -> Any:
    payload: dict[str, Any] = {
        "repo_id": repo_id,
        "task": "add input validation to the signup handler",
        "build": False,
    }
    payload.update(extra)
    return client.post("/v1/agent/run", json=payload, headers={"X-API-Key": raw_key})


def test_opt_in_push_creates_pr_and_audit_record(client: TestClient, gh: FakeGitHub) -> None:
    raw_key = _connected_user_key(client)
    repo_id = _ingest_via_connect(client, raw_key)
    client.app.state.external_backend = FakeBackend()
    response = _run_agent(client, raw_key, repo_id, push_to_github=True)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["push"]["status"] == "created"
    assert data["push"]["pr_url"] == "https://github.com/octocat/secret-app/pull/7"
    assert data["push"]["branch"].startswith("aethermind/agent-")
    assert data["run_id"] in data["push"]["branch"]
    # PR body is honest + complete: plan, changes, review, build state.
    pr_body = gh.calls("POST", "/pulls")[0]
    assert pr_body is not None
    assert "Build was not run" in pr_body["body"]
    assert "Add input validation to signup" in pr_body["body"]
    assert FAKE_TOKEN not in response.text
    assert FAKE_TOKEN not in json.dumps(pr_body)
    # Audit record persisted with user/repo/branch/PR URL.
    user = client.app.state.user_store.get_user_by_email("ada@example.com")
    pushes = client.app.state.usage_store.list_agent_pushes(user.id)
    assert len(pushes) == 1
    assert pushes[0].status == "created"
    assert pushes[0].repo_full_name == "octocat/secret-app"
    assert pushes[0].pr_url == data["push"]["pr_url"]
    assert FAKE_TOKEN not in repr(pushes[0])


def test_default_run_makes_zero_github_write_calls(client: TestClient, gh: FakeGitHub) -> None:
    raw_key = _connected_user_key(client)
    repo_id = _ingest_via_connect(client, raw_key)
    client.app.state.external_backend = FakeBackend()
    response = _run_agent(client, raw_key, repo_id)  # push_to_github omitted → default off
    assert response.status_code == 200, response.text
    assert response.json()["push"]["status"] == "not_requested"
    assert gh.requests == []


def test_public_ingest_is_not_eligible(client: TestClient, gh: FakeGitHub) -> None:
    raw_key = _connected_user_key(client)
    ingest = client.post(
        "/v1/repos/ingest",
        json={"git_url": "https://github.com/octocat/secret-app.git"},
        headers={"X-API-Key": raw_key},
    )
    assert ingest.status_code == 200, ingest.text
    assert ingest.json()["source"] == "public"
    repo_id = str(ingest.json()["repo_id"])
    client.app.state.external_backend = FakeBackend()
    response = _run_agent(client, raw_key, repo_id, push_to_github=True)
    assert response.status_code == 200, response.text
    push = response.json()["push"]
    assert push["status"] == "not_eligible"
    assert "GitHub Connect" in push["reason"]
    assert gh.requests == []


def test_invalid_patch_means_no_push(client: TestClient, gh: FakeGitHub) -> None:
    raw_key = _connected_user_key(client)
    repo_id = _ingest_via_connect(client, raw_key)
    bad_diff = "--- a/app.py\n+++ b/app.py\n@@ -9,9 +9,9 @@\n-nonexistent context\n"
    client.app.state.external_backend = FakeBackend(act_diff=bad_diff)
    response = _run_agent(client, raw_key, repo_id, push_to_github=True)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["patches"] == []
    assert data["push"]["status"] == "no_patch"
    assert gh.requests == []


def test_github_403_push_fails_but_run_still_returns_patch(
    client: TestClient, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh.refuse = {"POST /repos/octocat/secret-app/pulls": 403}
    raw_key = _connected_user_key(client)
    repo_id = _ingest_via_connect(client, raw_key)
    client.app.state.external_backend = FakeBackend()
    response = _run_agent(client, raw_key, repo_id, push_to_github=True)
    assert response.status_code == 200, response.text
    data = response.json()
    assert len(data["patches"]) == 1  # the run itself succeeded
    assert data["push"]["status"] == "failed"
    assert "403" in data["push"]["reason"]
    assert FAKE_TOKEN not in response.text
    user = client.app.state.user_store.get_user_by_email("ada@example.com")
    pushes = client.app.state.usage_store.list_agent_pushes(user.id)
    assert len(pushes) == 1 and pushes[0].status == "failed"


def test_env_key_cannot_push_even_for_github_sourced_repo(
    client: TestClient, gh: FakeGitHub
) -> None:
    # A repo in an env-key bucket can never be push-eligible: env keys
    # have no account and no GitHub connection behind them.
    raw_key = _connected_user_key(client)
    repo_id = _ingest_via_connect(client, raw_key)
    client.app.state.external_backend = FakeBackend()
    foreign = _run_agent(client, ENV_KEY, repo_id, push_to_github=True)
    assert foreign.status_code == 404  # env key cannot even see the repo
    assert gh.requests == []
