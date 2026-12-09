"""Architecture Intelligence T3/T4 — API surface, jobs, DNA, planner.

End to end through HTTP with the real scan machinery: a fake clone
writes the scratch multi-module repo (import cycle pkg ↔ web, a
re-export, an external import), the scan job runs (synchronously
scheduled, the Phase 2 test pattern), and the architecture summary,
dependency graph (confirmed vs inferred), symbol search, graph-fed
Project DNA and planner context are asserted. A second scan after
editing one file proves the incremental path at the API level, and
a second tenant proves ownership-as-404 on every new endpoint.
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

PASSWORD = "arch" "-test-" "password"

REPO_FILES = {
    "pkg/__init__.py": "from pkg.core import run\n",
    "pkg/core.py": (
        "import os\nfrom pkg import util\nfrom web.app import handler\n\n"
        "def run():\n    return util.help_me()\n"
    ),
    "pkg/util.py": "from pkg.core import run\n\ndef help_me():\n    return run\n",
    "web/app.py": "from pkg.core import run\n\ndef handler():\n    return run()\n",
    "main.py": (
        "from web.app import handler\n\n"
        'if __name__ == "__main__":\n    handler()\n'
    ),
    "pyproject.toml": '[project]\nname = "demo"\ndependencies = ["fastapi>=0.1", "pytest"]\n',
}

PLAN_JSON = json.dumps(
    {
        "summary": "Annotate run().",
        "steps": [{"id": "s1", "title": "Change", "detail": ""}],
        "actions": [
            {"action_id": "x1", "step_id": "s1", "tool": "propose-patch",
             "arguments": {}, "rationale": "propose"},
        ],
        "patches": [
            {"path": "pkg/core.py",
             "diff": "--- a/pkg/core.py\n+++ b/pkg/core.py\n@@ -4,2 +4,2 @@\n"
                     " def run():\n-    return util.help_me()\n+    return util.help_me()  # go\n",
             "summary": "annotate"},
        ],
    }
)

PROMPTS: list[str] = []


def _fake_clone(url: str, dest: Path, _timeout: int) -> None:
    dest.mkdir(parents=True)
    for rel, text in REPO_FILES.items():
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


def _public_resolver(_host: str) -> list[str]:
    return ["93.184.216.34"]


def _model_complete(_app: Any, prompt: str) -> str:
    PROMPTS.append(prompt)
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
    PROMPTS.clear()
    return TestClient(create_app())


def _user_key(client: TestClient, email: str) -> str:
    body = client.post(
        "/v1/auth/register", json={"email": email, "password": PASSWORD}
    ).json()
    token = body["access_token"]
    key = client.post(
        "/v1/auth/keys", json={"label": "arch"},
        headers={"Authorization": f"Bearer {token}"},
    ).json()["api_key"]
    return str(key)


def _h(key: str) -> dict[str, str]:
    return {"X-API-Key": key}


def _setup_project(client: TestClient, key: str) -> tuple[str, str]:
    project = client.post("/v1/projects", json={"name": "Demo"}, headers=_h(key))
    assert project.status_code == 201, project.text
    project_id = project.json()["id"]
    link = client.post(
        f"/v1/projects/{project_id}/repositories/ingest",
        json={"git_url": "https://github.com/acme/demo.git"},
        headers=_h(key),
    )
    assert link.status_code == 201, link.text
    return project_id, link.json()["id"]


def _scan(client: TestClient, key: str, project_id: str) -> dict[str, Any]:
    posted = client.post(
        f"/v1/projects/{project_id}/architecture/scan", json={}, headers=_h(key)
    )
    assert posted.status_code == 202, posted.text
    job = client.get(
        f"/v1/projects/{project_id}/architecture/jobs/{posted.json()['id']}",
        headers=_h(key),
    )
    assert job.status_code == 200, job.text
    assert job.json()["status"] == "completed", job.json()
    return job.json()


def test_scan_graph_dna_and_symbols(api_client: TestClient) -> None:
    key = _user_key(api_client, "ada@example.com")
    project_id, _link_id = _setup_project(api_client, key)

    # Nothing scanned yet: honest 404s.
    assert api_client.get(
        f"/v1/projects/{project_id}/architecture", headers=_h(key)
    ).status_code == 404

    job = _scan(api_client, key, project_id)
    assert job["snapshot_id"]

    view = api_client.get(
        f"/v1/projects/{project_id}/architecture", headers=_h(key)
    ).json()
    snapshot = view["snapshot"]
    assert snapshot["version"] == 1
    summary = snapshot["summary"]
    assert summary["frameworks"] == ["fastapi", "pytest"]
    assert summary["entry_points"] == ["main.py"]
    module_cycles = [
        c for c in summary["circular_dependencies"] if c["scope"] == "module"
    ]
    assert module_cycles and set(module_cycles[0]["members"]) == {"pkg", "web"}

    deps = api_client.get(
        f"/v1/projects/{project_id}/dependencies", headers=_h(key)
    ).json()
    assert deps["level"] == "module"
    edge_map = {(e["source"], e["target"]): e for e in deps["edges"]}
    assert edge_map[("pkg", "web")]["confidence"] == "confirmed"
    assert edge_map[("web", "pkg")]["confidence"] == "confirmed"
    assert ("pkg", "external:os") in edge_map

    file_deps = api_client.get(
        f"/v1/projects/{project_id}/dependencies?level=file", headers=_h(key)
    ).json()
    file_edges = {(e["source"], e["target"]): e for e in file_deps["edges"]}
    assert file_edges[("pkg/core.py", "pkg/util.py")]["confidence"] == "inferred"
    assert file_edges[("pkg/core.py", "web/app.py")]["confidence"] == "confirmed"

    symbols = api_client.get(
        f"/v1/projects/{project_id}/architecture/symbols?q=help_me",
        headers=_h(key),
    ).json()
    assert symbols["total"] == 1
    assert symbols["data"][0]["qualified_name"] == "help_me"
    assert symbols["data"][0]["file_path"] == "pkg/util.py"
    assert symbols["data"][0]["kind"] == "function"

    # DNA is now graph-fed: source names the graph, the section
    # carries modules and the cycle, shape unchanged.
    dna = api_client.get(f"/v1/projects/{project_id}/dna", headers=_h(key)).json()
    arch = dna["content"]["architecture"]
    assert "architecture graph" in arch["source"]
    assert arch["values"]["snapshot_version"] == 1
    assert arch["values"]["circular_dependencies"]
    module_names = {m["name"] for m in arch["values"]["modules"]}
    assert {"pkg", "web", "(root)"} <= module_names


def test_incremental_rescan_via_api(
    api_client: TestClient, tmp_path: Path
) -> None:
    key = _user_key(api_client, "grace@example.com")
    project_id, _link_id = _setup_project(api_client, key)
    _scan(api_client, key, project_id)

    roots = list((tmp_path / "ws").glob("*/*/pkg/util.py"))
    assert len(roots) == 1
    roots[0].write_text(
        "from pkg.core import run\n\ndef help_me():\n    return run\n\n"
        "def extra():\n    return 1\n",
        encoding="utf-8",
    )
    _scan(api_client, key, project_id)
    view = api_client.get(
        f"/v1/projects/{project_id}/architecture", headers=_h(key)
    ).json()
    assert view["snapshot"]["version"] == 2
    summary = view["snapshot"]["summary"]
    assert summary["files_reparsed"] == 1
    assert summary["files_carried"] == summary["file_count"] - 1
    symbols = api_client.get(
        f"/v1/projects/{project_id}/architecture/symbols?q=extra",
        headers=_h(key),
    ).json()
    assert symbols["total"] == 1
    # The first snapshot is immutable: version 2 did not rewrite it.
    dna = api_client.get(f"/v1/projects/{project_id}/dna", headers=_h(key)).json()
    assert dna["content"]["architecture"]["values"]["snapshot_version"] == 2


def test_planner_prompt_carries_architecture(api_client: TestClient) -> None:
    key = _user_key(api_client, "linus@example.com")
    project_id, link_id = _setup_project(api_client, key)
    _scan(api_client, key, project_id)
    session = api_client.post(
        "/v1/sessions", json={"project_id": project_id}, headers=_h(key)
    )
    assert session.status_code == 201, session.text
    task = api_client.post(
        "/v1/tasks",
        json={
            "session_id": session.json()["id"],
            "repository_id": link_id,
            "description": "Annotate run() in the core module",
        },
        headers=_h(key),
    )
    assert task.status_code == 202, task.text
    assert PROMPTS, "planner never called the model"
    prompt = PROMPTS[-1]
    assert "<<<ARCHITECTURE>>>" in prompt
    assert "circular_dependencies" in prompt
    assert '"pkg"' in prompt


def test_scan_job_completed_despite_post_scan_failure(
    api_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression (item 10): the snapshot bundle commits before the
    audit event is recorded. A failure in that post-scan step used
    to flip the job to ``failed`` with a NULL snapshot_id even
    though the snapshot was already served. The job must stay
    ``completed`` WITH its snapshot_id."""
    from packages.agent_engine import architecture_service

    def _boom(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("audit store unavailable")

    monkeypatch.setattr(architecture_service.audit_writer, "record_event", _boom)
    key = _user_key(api_client, "postscan@example.com")
    project_id, _link_id = _setup_project(api_client, key)
    job = _scan(api_client, key, project_id)
    assert job["status"] == "completed", job
    assert job["snapshot_id"]
    assert not job["error"]
    view = api_client.get(
        f"/v1/projects/{project_id}/architecture", headers=_h(key)
    ).json()
    assert view["snapshot"]["id"] == job["snapshot_id"]


def test_scan_job_recovers_from_caller_side_timeout(
    api_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression (item 10, live root cause): the persistence
    backend bounds DB calls with a caller-side timeout — the write
    commits on the backend loop while the caller sees TimeoutError
    (whose str() is empty). The bundle call is simulated that way:
    it persists the snapshot, then raises. The job must still end
    ``completed`` with the snapshot_id, not failed/empty/NULL."""
    from apps.api.core.task_store import TaskStore

    original = TaskStore.create_architecture_snapshot_bundle

    def _commit_then_timeout(self: Any, **kwargs: Any) -> Any:
        # The real defect commits AFTER the caller has already timed
        # out (the backend coroutine outlives the caller-side bound):
        # schedule the commit 2s out and raise immediately.
        import threading

        threading.Timer(2.0, lambda: original(self, **kwargs)).start()
        raise TimeoutError()

    monkeypatch.setattr(
        TaskStore, "create_architecture_snapshot_bundle", _commit_then_timeout
    )
    key = _user_key(api_client, "timeoutscan@example.com")
    project_id, _link_id = _setup_project(api_client, key)
    job = _scan(api_client, key, project_id)
    assert job["status"] == "completed", job
    assert job["snapshot_id"]
    view = api_client.get(
        f"/v1/projects/{project_id}/architecture", headers=_h(key)
    ).json()
    assert view["snapshot"]["id"] == job["snapshot_id"]


def test_scan_job_failure_records_real_error(
    api_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression (item 10): a forced scan failure leaves a failed
    job whose error is never empty — even when the exception itself
    stringifies to ``""``."""
    from packages.agent_engine import architecture_service

    def _fail(*_args: Any, **_kwargs: Any) -> None:
        raise Exception()  # noqa: BLE001 - deliberately message-less

    monkeypatch.setattr(architecture_service, "scan_repository", _fail)
    key = _user_key(api_client, "failscan@example.com")
    project_id, _link_id = _setup_project(api_client, key)
    posted = api_client.post(
        f"/v1/projects/{project_id}/architecture/scan", json={}, headers=_h(key)
    )
    assert posted.status_code == 202, posted.text
    job = api_client.get(
        f"/v1/projects/{project_id}/architecture/jobs/{posted.json()['id']}",
        headers=_h(key),
    ).json()
    assert job["status"] == "failed", job
    assert job["error"], job
    assert job["snapshot_id"] is None


def test_cross_tenant_404s(api_client: TestClient) -> None:
    key = _user_key(api_client, "owner@example.com")
    other = _user_key(api_client, "intruder@example.com")
    project_id, _link_id = _setup_project(api_client, key)
    job = _scan(api_client, key, project_id)

    for method, url in [
        ("GET", f"/v1/projects/{project_id}/architecture"),
        ("GET", f"/v1/projects/{project_id}/dependencies"),
        ("GET", f"/v1/projects/{project_id}/architecture/symbols"),
        ("GET", f"/v1/projects/{project_id}/architecture/jobs/{job['id']}"),
        ("POST", f"/v1/projects/{project_id}/architecture/scan"),
    ]:
        response = api_client.request(method, url, json={}, headers=_h(other))
        assert response.status_code == 404, (method, url, response.text)
