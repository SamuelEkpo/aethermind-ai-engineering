"""Specialist Agents framework (Rev 2.0 Capability 8, T12) — Batch G.

A specialist is a role over the existing planner/executor/approval
engine, delegated by an assignment (Batch G's adaptation of T12's
subtask delegation — the T8 subtask graph was never built, so the
specialist's work is a plan under the SAME task and approval trail).

Release gates proven here:

- definitions are seeded data whose tool subsets are validated
  against the live registry (no restore-checkpoint, ever);
- planning under an assignment is actually scoped: the profile and
  scope note are in the prompt, out-of-subset model proposals are
  dropped and recorded, and the plan carries specialist metadata;
- NEGATIVE (a): the executor refuses an out-of-subset action even
  with a GRANTED approval for the parent task, and records the
  refusal as an event + a blocked tool execution;
- NEGATIVE (b): a specialist plan without a granted approval is
  refused exactly like a core plan (approval_missing, nothing runs);
- API: owner scoping / ownership-as-404 for agents + assignments.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from apps.api.core import customer_repos, persistence
from apps.api.core.config import settings
from apps.api.core.customer_repos import IngestedRepo
from apps.api.core.sandbox import BuildOutcome, SandboxProvider
from apps.api.core.task_store import ConflictError, TaskStore
from apps.api.main import create_app
from apps.api.routes import tasks as tasks_routes
from fastapi.testclient import TestClient
from packages.agent_engine import approvals as approval_engine
from packages.agent_engine import executor as executor_module
from packages.agent_engine import planner as planner_module
from packages.agent_engine.specialists import SpecialistProfile, validate_subset
from packages.code_intelligence import RepoIndex

OWNER = "user-1"
NOW = "2026-12-09T00:00:00+00:00"
PASSWORD = "correct-horse" + "-battery-9!"

APP_PY = "def add(a, b):\n    return a + b\n"
TEST_PY = "from app import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"
COMMENT_DIFF = """--- a/app.py
+++ b/app.py
@@ -1,2 +1,2 @@
 def add(a, b):
-    return a + b
+    return a + b  # addition
"""

PLAN_JSON = json.dumps(
    {
        "summary": "Annotate add() and verify with the test suite.",
        "steps": [{"id": "s1", "title": "Patch + verify", "detail": ""}],
        "actions": [
            {"action_id": "x0", "step_id": "s1", "tool": "apply-patch",
             "arguments": {}, "rationale": "Apply the change."},
            {"action_id": "x1", "step_id": "s1", "tool": "run-test",
             "arguments": {"command": "pytest"}, "rationale": "Verify."},
            {"action_id": "x2", "step_id": "s1", "tool": "push-pr",
             "arguments": {"repo_id": "l1", "branch": "b", "change_ids": ["c1"]},
             "rationale": "Open a PR."},
        ],
        "patches": [{"path": "app.py", "diff": COMMENT_DIFF, "summary": "Comment."}],
    }
)


class StubProvider(SandboxProvider):
    name = "stub"
    isolation = "test double — no customer code executed"

    def available(self) -> tuple[bool, str]:
        return True, ""

    def execute(self, *, files: dict[str, str], stack: str, tool: Any, plan: Any,
                build_timeout_seconds: int, install_timeout_seconds: int) -> BuildOutcome:
        return BuildOutcome(
            status="passed", stack=stack or "python", log_tail="1 passed",
            commands=["pytest"], sandbox="stub", isolation=self.isolation,
        )


def _repo(tmp_path: Path) -> IngestedRepo:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "app.py").write_text(APP_PY, encoding="utf-8")
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_app.py").write_text(TEST_PY, encoding="utf-8")
    return IngestedRepo(
        repo_id="repo-1", git_url="https://example.com/r.git", root=tmp_path,
        size_bytes=128, index=RepoIndex.build(tmp_path), source="public",
    )


def _store_with_task() -> TaskStore:
    store = TaskStore(persistence.InMemoryBackend())
    store.create_project(
        {"id": "p1", "owner_user_id": OWNER, "name": "P", "description": None,
         "default_runtime": "cloud", "status": "active", "created_at": NOW, "updated_at": NOW}
    )
    store.create_session(
        {"id": "s1", "project_id": "p1", "owner_user_id": OWNER, "title": None,
         "status": "active", "created_at": NOW, "updated_at": NOW}
    )
    store.create_task(
        {"id": "t1", "session_id": "s1", "project_id": "p1", "repository_id": "l1",
         "owner_user_id": OWNER, "description": "Review add() and run the tests",
         "kind": "feature", "status": "created", "current_plan_id": None,
         "failure_reason": None, "created_at": NOW, "updated_at": NOW}
    )
    return store


def _assign(store: TaskStore, slug: str, note: str = "bounded scope") -> Any:
    store.ensure_specialist_definitions()
    definition = store.get_agent_definition_by_slug(slug)
    assert definition is not None
    return store.create_agent_assignment(
        {"id": f"asg-{slug}", "task_id": "t1", "definition_id": definition.id,
         "owner_user_id": OWNER, "scope_note": note, "status": "assigned",
         "plan_id": None, "created_by": OWNER, "created_at": NOW, "updated_at": NOW}
    )


def _profile(store: TaskStore, slug: str, note: str = "bounded scope") -> SpecialistProfile:
    assignment = _assign(store, slug, note)
    definition = store.get_agent_definition(assignment.definition_id)
    assert definition is not None
    return SpecialistProfile(
        assignment_id=assignment.id, definition_id=definition.id, slug=definition.slug,
        name=definition.name, system_prompt_scope=definition.system_prompt_scope,
        allowed_tools=definition.allowed_tools(), scope_note=assignment.scope_note,
        model_preference=definition.model_preference,
    )


def _plan(store: TaskStore, repo: IngestedRepo, specialist: SpecialistProfile | None = None,
          captured: list[str] | None = None) -> Any:
    async def complete(prompt: str) -> str:
        if captured is not None:
            captured.append(prompt)
        return PLAN_JSON

    task = store.get_task(OWNER, "t1")
    return asyncio.run(
        planner_module.run_planning(
            store, task=task, repo=repo, complete=complete,
            charge=lambda: None, model_name="double", specialist=specialist,
        )
    )


def _grant_pending(store: TaskStore) -> Any:
    task = store.get_task(OWNER, "t1")
    assert task is not None and task.current_plan_id
    plan = store.get_plan(OWNER, task.current_plan_id)
    assert plan is not None
    approval = store.approval_for_plan(plan.id, ("pending",))
    assert approval is not None
    return approval_engine.grant(store, task=task, approval=approval, decided_by=OWNER, note=None)


def _events(store: TaskStore) -> list[Any]:
    events, _total = store.list_events(OWNER, "t1", limit=500)
    return events


# ---------------------------------------------------------------------------
# Definitions: seeding + subset validation
# ---------------------------------------------------------------------------


def test_builtin_definitions_seeded_with_valid_subsets() -> None:
    store = TaskStore(persistence.InMemoryBackend())
    definitions = store.ensure_specialist_definitions()
    assert {d.slug for d in definitions} == {
        "testing", "documentation", "code-review", "debugging", "security-review",
    }
    # Idempotent: seeding again creates no duplicates.
    assert len(store.ensure_specialist_definitions()) == 5
    for definition in definitions:
        assert definition.is_builtin == 1 and definition.enabled == 1
        allowed = definition.allowed_tools()
        assert allowed  # non-empty
        assert "restore-checkpoint" not in allowed
        assert validate_subset(list(allowed)) == list(allowed)
    review = store.get_agent_definition_by_slug("code-review")
    assert review is not None
    # Read-only: no patching, applying, running or pushing.
    assert set(review.allowed_tools()) == {
        "inspect-repo", "search-code", "read-file", "generate-plan",
    }
    testing = store.get_agent_definition_by_slug("testing")
    assert testing is not None
    assert "run-test" in testing.allowed_tools()
    assert "push-pr" not in testing.allowed_tools()


def test_validate_subset_rejects_unknown_and_restore() -> None:
    with pytest.raises(ValueError):
        validate_subset(["inspect-repo", "run-everything"])
    with pytest.raises(ValueError):
        validate_subset(["restore-checkpoint"])
    with pytest.raises(ValueError):
        validate_subset([])


def test_assignment_lifecycle_at_store_level() -> None:
    store = _store_with_task()
    assignment = _assign(store, "testing", "cover add() only")
    assert assignment.status == "assigned"
    listed = store.list_agent_assignments(OWNER, "t1")
    assert [a.id for a in listed] == [assignment.id]
    store.update_agent_assignment(OWNER, assignment.id, {"status": "planned", "plan_id": "pl1"})
    updated = store.get_agent_assignment(OWNER, assignment.id)
    assert updated is not None and updated.status == "planned" and updated.plan_id == "pl1"
    # Owner scoping: another owner sees nothing.
    assert store.get_agent_assignment("someone-else", assignment.id) is None
    assert store.list_agent_assignments("someone-else", "t1") == []


# ---------------------------------------------------------------------------
# Scoped planning
# ---------------------------------------------------------------------------


def test_specialist_planning_context_and_subset_filtering(tmp_path: Path) -> None:
    store = _store_with_task()
    repo = _repo(tmp_path / "src")
    profile = _profile(store, "code-review", "review only app.py")
    captured: list[str] = []
    plan = _plan(store, repo, specialist=profile, captured=captured)

    # The scoped context is actually applied to the prompt.
    prompt = captured[0]
    assert "SPECIALIST ASSIGNMENT" in prompt
    assert "Code Review Specialist" in prompt
    assert "review only app.py" in prompt
    assert "SPECIALIST_SCOPE" in prompt

    data = plan.plan_data()
    tools = {a["tool"] for a in data["actions"]}
    # The model proposed patches + run-test + push-pr; a read-only
    # review specialist keeps NONE of them — only in-subset actions.
    assert tools == {"inspect-repo", "search-code", "generate-plan"}
    assert data["changes"] == []
    assert store.list_file_changes(OWNER, "t1") == []

    meta = data["specialist"]
    assert meta["slug"] == "code-review"
    assert meta["assignment_id"] == profile.assignment_id
    assert meta["allowed_tools"] == list(profile.allowed_tools)
    dropped_tools = {d["tool"] for d in meta["dropped_actions"]}
    assert {"propose-patch", "run-test", "push-pr"} <= dropped_tools

    # Attribution: assignment advanced, specialist.planned event emitted.
    assignment = store.get_agent_assignment(OWNER, profile.assignment_id)
    assert assignment is not None and assignment.status == "planned"
    assert assignment.plan_id == plan.id
    planned = [e for e in _events(store) if e.event_type == "specialist.planned"]
    assert len(planned) == 1
    assert planned[0].payload()["specialist_name"] == "Code Review Specialist"


# ---------------------------------------------------------------------------
# Executor enforcement — the two negative proofs
# ---------------------------------------------------------------------------


def test_executor_refuses_out_of_subset_despite_granted_approval(tmp_path: Path) -> None:
    """(a) A granted approval for the parent task does NOT widen the
    specialist's subset: run-test and push-pr are refused for the
    Documentation Specialist, while its in-subset apply-patch runs."""
    store = _store_with_task()
    repo = _repo(tmp_path / "src")
    profile = _profile(store, "documentation")  # apply-patch yes; run/push NO
    # Plan through the normal (core) flow: apply-patch + run-test + push-pr.
    plan = _plan(store, repo)
    _grant_pending(store)
    # The plan is then executed under the documentation assignment:
    # stamp the specialist metadata exactly as specialist planning would.
    data = plan.plan_data()
    data["specialist"] = profile.metadata()
    store._update("plans", {"id": plan.id}, {"plan_json": json.dumps(data)})

    task = store.get_task(OWNER, "t1")
    assert task is not None
    summary = asyncio.run(
        executor_module.execute_task(
            store, task=task, repo=repo, provider=StubProvider(),
            workspace_root=tmp_path / "wsroot",
        )
    )
    by_tool = {r["tool"]: r["status"] for r in summary["results"]}
    assert by_tool["apply-patch"] == "succeeded"  # in-subset: runs
    assert by_tool["run-test"] == "blocked"  # out-of-subset: refused
    assert by_tool["push-pr"] == "blocked"  # out-of-subset: refused

    # The refusals are recorded: blocked executions + specialist events.
    executions = store.list_tool_executions(OWNER, "t1")
    blocked = {e.tool for e in executions if e.status == "blocked"}
    assert blocked == {"run-test", "push-pr"}
    refused_exec = next(e for e in executions if e.tool == "run-test")
    assert refused_exec.error and "outside the" in refused_exec.error
    refused = [e for e in _events(store) if e.event_type == "specialist.tool_refused"]
    assert {e.payload()["tool"] for e in refused} == {"run-test", "push-pr"}
    assert all(
        e.payload()["specialist_name"] == "Documentation Specialist" for e in refused
    )
    # The in-subset apply really happened; no test run was created.
    assert all(c.status == "applied" for c in store.list_file_changes(OWNER, "t1"))
    assert store.list_test_runs(OWNER, "t1") == []
    # Assignment closed out by the executor.
    assignment = store.get_agent_assignment(OWNER, profile.assignment_id)
    assert assignment is not None and assignment.status == "completed"


def test_specialist_plan_without_approval_refused_like_core(tmp_path: Path) -> None:
    """(b) No granted approval → approval_missing, exactly as for a
    core plan; the specialist gets no standing authority."""
    store = _store_with_task()
    repo = _repo(tmp_path / "src")
    profile = _profile(store, "testing")
    plan = _plan(store, repo, specialist=profile)
    tools = {a["tool"] for a in plan.plan_data()["actions"]}
    assert "run-test" in tools  # an executable P2 action exists

    task = store.get_task(OWNER, "t1")
    assert task is not None
    with pytest.raises(ConflictError) as excinfo:
        asyncio.run(
            executor_module.execute_task(
                store, task=task, repo=repo, provider=StubProvider(),
                workspace_root=tmp_path / "wsroot",
            )
        )
    assert excinfo.value.code == "approval_missing"
    executions = store.list_tool_executions(OWNER, "t1")
    assert [e for e in executions if e.permission_level in ("P2", "P3")] == []
    assert store.list_test_runs(OWNER, "t1") == []


# ---------------------------------------------------------------------------
# API surface
# ---------------------------------------------------------------------------


def _fake_clone(url: str, dest: Path, _timeout: int) -> None:
    dest.mkdir(parents=True)
    (dest / "app.py").write_text(APP_PY, encoding="utf-8")
    tests = dest / "tests"
    tests.mkdir()
    (tests / "test_app.py").write_text(TEST_PY, encoding="utf-8")


@pytest.fixture()
def api_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    from apps.api.core.security import hash_api_key

    monkeypatch.setattr(settings, "api_key_hashes", hash_api_key("am_env_key_for_tests"))
    monkeypatch.setattr(settings, "customer_workspace_root", str(tmp_path / "ws"))
    monkeypatch.setattr(customer_repos, "clone_repo", _fake_clone)
    monkeypatch.setattr(customer_repos, "_default_resolver", lambda _host: ["93.184.216.34"])
    monkeypatch.setattr(tasks_routes, "_model_complete", lambda _app, _prompt: PLAN_JSON)

    def sync_schedule(request: Any, *, store: Any, task: Any, repo: Any,
                      failure_block: Any = None, specialist: Any = None) -> None:
        import threading

        def _run() -> None:
            asyncio.run(
                tasks_routes._run_planning_job(
                    store=store, task=task, repo=repo, app=request.app,
                    usage_store=tasks_routes.quota.get_store(request),
                    customer_id=customer_repos.customer_id_for_request(request),
                    failure_block=failure_block, specialist=specialist,
                )
            )

        thread = threading.Thread(target=_run)
        thread.start()
        thread.join(timeout=60)

    monkeypatch.setattr(tasks_routes, "_schedule_planning", sync_schedule)
    return TestClient(create_app())


def _user_key(client: TestClient, email: str) -> str:
    body = client.post("/v1/auth/register", json={"email": email, "password": PASSWORD}).json()
    token = body["access_token"]
    key = client.post(
        "/v1/auth/keys", json={"label": "spec"},
        headers={"Authorization": f"Bearer {token}"},
    ).json()["api_key"]
    return str(key)


def _h(key: str) -> dict[str, str]:
    return {"X-API-Key": key}


def _setup_task(client: TestClient, key: str) -> str:
    project = client.post("/v1/projects", json={"name": "Alpha"}, headers=_h(key))
    assert project.status_code == 201, project.text
    project_id = project.json()["id"]
    link = client.post(
        f"/v1/projects/{project_id}/repositories/ingest",
        json={"git_url": "https://github.com/acme/alpha.git"}, headers=_h(key),
    )
    assert link.status_code == 201, link.text
    session = client.post("/v1/sessions", json={"project_id": project_id}, headers=_h(key))
    assert session.status_code == 201, session.text
    task = client.post(
        "/v1/tasks",
        json={"session_id": session.json()["id"], "repository_id": link.json()["id"],
              "description": "Annotate the add function and run the tests"},
        headers=_h(key),
    )
    assert task.status_code == 202, task.text
    return str(task.json()["id"])


def test_agents_and_assignment_flow(api_client: TestClient) -> None:
    key = _user_key(api_client, "ada@example.com")
    agents = api_client.get("/v1/agents", headers=_h(key))
    assert agents.status_code == 200, agents.text
    slugs = {d["slug"] for d in agents.json()["data"]}
    assert slugs == {"testing", "documentation", "code-review", "debugging", "security-review"}
    review = next(d for d in agents.json()["data"] if d["slug"] == "code-review")
    assert "apply-patch" not in review["allowed_tools"]

    task_id = _setup_task(api_client, key)
    created = api_client.post(
        f"/v1/tasks/{task_id}/assignments",
        json={"slug": "code-review", "scope_note": "review app.py only"},
        headers=_h(key),
    )
    assert created.status_code == 201, created.text
    assignment = created.json()
    assert assignment["specialist_slug"] == "code-review"
    assert assignment["status"] == "assigned"

    listed = api_client.get(f"/v1/tasks/{task_id}/assignments", headers=_h(key)).json()
    assert listed["total"] == 1

    planned = api_client.post(
        f"/v1/tasks/{task_id}/assignments/{assignment['id']}/plan", headers=_h(key)
    )
    assert planned.status_code == 202, planned.text

    plan = api_client.get(f"/v1/tasks/{task_id}/plan", headers=_h(key)).json()
    assert plan["specialist"]["slug"] == "code-review"
    assert {a["tool"] for a in plan["actions"]} <= set(review["allowed_tools"])

    events = api_client.get(f"/v1/tasks/{task_id}/events?limit=200", headers=_h(key)).json()["data"]
    assigned_events = [e for e in events if e["event_type"] == "specialist.assigned"]
    assert len(assigned_events) == 1
    assert assigned_events[0]["payload"]["specialist_name"] == "Code Review Specialist"
    planned_events = [e for e in events if e["event_type"] == "specialist.planned"]
    assert len(planned_events) == 1

    after = api_client.get(f"/v1/tasks/{task_id}/assignments", headers=_h(key)).json()["data"]
    assert after[0]["status"] == "planned" and after[0]["plan_id"] == plan["id"]


def test_assignment_owner_scoping_and_404s(api_client: TestClient) -> None:
    key = _user_key(api_client, "ada@example.com")
    other = _user_key(api_client, "mallory@example.com")
    task_id = _setup_task(api_client, key)
    created = api_client.post(
        f"/v1/tasks/{task_id}/assignments", json={"slug": "testing"}, headers=_h(key)
    )
    assert created.status_code == 201
    assignment_id = created.json()["id"]

    # Cross-tenant: the task itself is invisible, so everything 404s.
    for method, url in (
        ("GET", f"/v1/tasks/{task_id}/assignments"),
        ("POST", f"/v1/tasks/{task_id}/assignments"),
        ("POST", f"/v1/tasks/{task_id}/assignments/{assignment_id}/plan"),
    ):
        response = api_client.request(method, url, json={"slug": "testing"}, headers=_h(other))
        assert response.status_code == 404, (method, url, response.text)

    # Unknown specialist / unknown task / unknown assignment.
    assert api_client.post(
        f"/v1/tasks/{task_id}/assignments", json={"slug": "nope"}, headers=_h(key)
    ).status_code == 404
    assert api_client.post(
        "/v1/tasks/no-such-task/assignments", json={"slug": "testing"}, headers=_h(key)
    ).status_code == 404
    assert api_client.post(
        f"/v1/tasks/{task_id}/assignments/no-such-assignment/plan", headers=_h(key)
    ).status_code == 404
    assert api_client.get("/v1/tasks/no-such-task/assignments", headers=_h(key)).status_code == 404
