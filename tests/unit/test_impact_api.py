"""Change Impact Analysis (Rev 2.0 Capability 5, T10) — API surface.

End to end through HTTP with the real scan machinery (the
test_architecture_api pattern): an auth-shaped fixture repo is
ingested and scanned, then

- the what-if endpoint ``POST /v1/projects/{id}/impact/analyze``
  reports the middleware's dependents with evidence and persists
  the report,
- the plan-review endpoint ``GET /v1/tasks/{id}/impact`` computes
  the report for a plan proposing a middleware change (fake model,
  no real model call) and serves the stored report on re-read,
- honest failures: no scan → 404, empty input → 422, task without a
  plan → 404, cross-tenant → 404 everywhere.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from apps.api.core import customer_repos
from apps.api.core.config import settings
from apps.api.main import create_app
from apps.api.routes import projects as projects_routes
from apps.api.routes import tasks as tasks_routes
from fastapi.testclient import TestClient

PASSWORD = "impact" "-test-" "password"
MIDDLEWARE = "auth/middleware.py"

REPO_FILES = {
    "auth/__init__.py": "",
    "auth/middleware.py": "def require_auth():\n    return True\n",
    "web/__init__.py": "",
    "web/login.py": (
        "from auth.middleware import require_auth\n\n"
        "def login():\n    return require_auth()\n"
    ),
    "web/registration.py": (
        "from auth.middleware import require_auth\n\n"
        "def register():\n    return require_auth()\n"
    ),
    "web/protected.py": (
        "from auth.middleware import require_auth\n\n"
        "def protected():\n    return require_auth()\n"
    ),
    "main.py": (
        "from web.login import login\n\n"
        'if __name__ == "__main__":\n    login()\n'
    ),
    "tests/test_auth.py": (
        "from auth.middleware import require_auth\n\n"
        "def test_auth():\n    assert require_auth()\n"
    ),
    "pyproject.toml": '[project]\nname = "demo"\ndependencies = ["pytest"]\n',
}

PLAN_JSON = json.dumps(
    {
        "summary": "Tighten the auth middleware.",
        "steps": [{"id": "s1", "title": "Change", "detail": ""}],
        "actions": [
            {"action_id": "x1", "step_id": "s1", "tool": "propose-patch",
             "arguments": {"paths": [MIDDLEWARE]}, "rationale": "propose"},
        ],
        "patches": [
            {"path": MIDDLEWARE,
             "diff": "--- a/auth/middleware.py\n+++ b/auth/middleware.py\n"
                     "@@ -1,2 +1,2 @@\n def require_auth():\n"
                     "-    return True\n+    return True  # checked\n",
             "summary": "annotate"},
        ],
    }
)


def _fake_clone(url: str, dest: Path, _timeout: int) -> None:
    dest.mkdir(parents=True)
    for rel, text in REPO_FILES.items():
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


def _public_resolver(_host: str) -> list[str]:
    return ["93.184.216.34"]


def _model_complete(_app: Any, prompt: str) -> str:
    return PLAN_JSON


@pytest.fixture()
def api_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    from apps.api.core.security import hash_api_key

    monkeypatch.setattr(settings, "api_key_hashes", hash_api_key("am_env_key_for_tests"))
    monkeypatch.setattr(settings, "customer_workspace_root", str(tmp_path / "ws"))
    monkeypatch.setattr(customer_repos, "clone_repo", _fake_clone)
    monkeypatch.setattr(customer_repos, "_default_resolver", _public_resolver)
    monkeypatch.setattr(tasks_routes, "_model_complete", _model_complete)

    def sync_scan(request: Any, *, store: Any, owner_user_id: str, project: Any,
                  link: Any, repo: Any, job_id: str) -> None:
        from packages.agent_engine import architecture_service

        architecture_service.run_scan(
            store,
            owner_user_id=owner_user_id,
            project=project,
            link=link,
            repo=repo,
            job_id=job_id,
        )

    monkeypatch.setattr(projects_routes, "_schedule_scan", sync_scan)

    def sync_schedule(request: Any, *, store: Any, task: Any, repo: Any,
                      failure_block: Any = None) -> None:
        import threading

        def _run() -> None:
            asyncio.run(
                tasks_routes._run_planning_job(
                    store=store, task=task, repo=repo, app=request.app,
                    usage_store=tasks_routes.quota.get_store(request),
                    customer_id=customer_repos.customer_id_for_request(request),
                    failure_block=failure_block,
                )
            )

        thread = threading.Thread(target=_run)
        thread.start()
        thread.join(timeout=60)

    monkeypatch.setattr(tasks_routes, "_schedule_planning", sync_schedule)
    return TestClient(create_app())


def _user_key(client: TestClient, email: str) -> str:
    body = client.post(
        "/v1/auth/register", json={"email": email, "password": PASSWORD}
    ).json()
    token = body["access_token"]
    key = client.post(
        "/v1/auth/keys", json={"label": "impact"},
        headers={"Authorization": f"Bearer {token}"},
    ).json()["api_key"]
    return str(key)


def _h(key: str) -> dict[str, str]:
    return {"X-API-Key": key}


def _setup_project(client: TestClient, key: str, *, scan: bool = True) -> tuple[str, str]:
    project = client.post("/v1/projects", json={"name": "Demo"}, headers=_h(key))
    assert project.status_code == 201, project.text
    project_id = project.json()["id"]
    link = client.post(
        f"/v1/projects/{project_id}/repositories/ingest",
        json={"git_url": "https://github.com/acme/demo.git"},
        headers=_h(key),
    )
    assert link.status_code == 201, link.text
    if scan:
        posted = client.post(
            f"/v1/projects/{project_id}/architecture/scan", json={}, headers=_h(key)
        )
        assert posted.status_code == 202, posted.text
        job = client.get(
            f"/v1/projects/{project_id}/architecture/jobs/{posted.json()['id']}",
            headers=_h(key),
        )
        assert job.json()["status"] == "completed", job.json()
    return project_id, link.json()["id"]


def test_what_if_analyze_reports_dependents_with_evidence(api_client: TestClient) -> None:
    key = _user_key(api_client, "ada@example.com")
    project_id, _link_id = _setup_project(api_client, key)

    response = api_client.post(
        f"/v1/projects/{project_id}/impact/analyze",
        json={"files": [MIDDLEWARE]},
        headers=_h(key),
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["project_id"] == project_id
    assert body["task_id"] is None and body["plan_id"] is None
    assert body["input"] == {"files": [MIDDLEWARE], "symbols": []}
    report = body["report"]
    direct = {d["path"] for d in report["direct_dependents"]}
    assert {"web/login.py", "web/registration.py", "web/protected.py",
            "tests/test_auth.py"} <= direct
    indirect = {d["path"] for d in report["indirect_dependents"]}
    assert "main.py" in indirect
    tests = {t["path"]: t for t in report["affected_tests"]}
    assert tests["tests/test_auth.py"]["evidence_type"] == "dependency_edge"
    assert report["risk"]["label"] == "heuristic, not a guarantee"
    assert report["snapshot_version"] == 1

    # Symbol input resolves through the symbol index.
    by_symbol = api_client.post(
        f"/v1/projects/{project_id}/impact/analyze",
        json={"symbols": ["require_auth"]},
        headers=_h(key),
    )
    assert by_symbol.status_code == 201, by_symbol.text
    assert [c["path"] for c in by_symbol.json()["report"]["changed_files"]] == [MIDDLEWARE]


def test_what_if_requires_scan_and_input(api_client: TestClient) -> None:
    key = _user_key(api_client, "grace@example.com")
    project_id, _link_id = _setup_project(api_client, key, scan=False)

    missing = api_client.post(
        f"/v1/projects/{project_id}/impact/analyze",
        json={"files": [MIDDLEWARE]},
        headers=_h(key),
    )
    assert missing.status_code == 404, missing.text
    assert missing.json()["code"] == "architecture_not_found"

    empty = api_client.post(
        f"/v1/projects/{project_id}/impact/analyze",
        json={"files": [], "symbols": []},
        headers=_h(key),
    )
    assert empty.status_code == 422, empty.text
    assert empty.json()["code"] == "impact_input_empty"


def test_task_impact_from_plan(api_client: TestClient) -> None:
    key = _user_key(api_client, "linus@example.com")
    project_id, link_id = _setup_project(api_client, key)
    session = api_client.post(
        "/v1/sessions", json={"project_id": project_id}, headers=_h(key)
    )
    assert session.status_code == 201, session.text
    task = api_client.post(
        "/v1/tasks",
        json={
            "session_id": session.json()["id"],
            "repository_id": link_id,
            "description": "Tighten the auth middleware",
        },
        headers=_h(key),
    )
    assert task.status_code == 202, task.text
    task_id = task.json()["id"]

    response = api_client.get(f"/v1/tasks/{task_id}/impact", headers=_h(key))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["task_id"] == task_id
    assert body["plan_id"]
    assert body["input"]["files"] == [MIDDLEWARE]
    report = body["report"]
    direct = {d["path"] for d in report["direct_dependents"]}
    assert "web/login.py" in direct and "tests/test_auth.py" in direct

    # Second read serves the stored report (same id), not a recompute.
    again = api_client.get(f"/v1/tasks/{task_id}/impact", headers=_h(key))
    assert again.status_code == 200
    assert again.json()["id"] == body["id"]


def test_task_impact_without_plan_is_404(api_client: TestClient) -> None:
    key = _user_key(api_client, "hopper@example.com")
    response = api_client.get("/v1/tasks/no-such-task/impact", headers=_h(key))
    assert response.status_code == 404
    assert response.json()["code"] == "task_not_found"


def test_impact_cross_tenant_404s(api_client: TestClient) -> None:
    key = _user_key(api_client, "owner@example.com")
    other = _user_key(api_client, "intruder@example.com")
    project_id, link_id = _setup_project(api_client, key)
    session = api_client.post(
        "/v1/sessions", json={"project_id": project_id}, headers=_h(key)
    )
    task = api_client.post(
        "/v1/tasks",
        json={
            "session_id": session.json()["id"],
            "repository_id": link_id,
            "description": "Tighten the auth middleware",
        },
        headers=_h(key),
    )
    task_id = task.json()["id"]

    analyze = api_client.post(
        f"/v1/projects/{project_id}/impact/analyze",
        json={"files": [MIDDLEWARE]},
        headers=_h(other),
    )
    assert analyze.status_code == 404, analyze.text
    task_impact = api_client.get(f"/v1/tasks/{task_id}/impact", headers=_h(other))
    assert task_impact.status_code == 404, task_impact.text
