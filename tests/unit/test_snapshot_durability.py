"""Hardening item 6 — repository snapshot durability.

Ingested snapshots used to be process-local in practice: after an API
restart the materialised clone + index were gone (ephemeral disk) and
project-ingested repos had no registry row at all, so every link-based
resolution 404'd ``repository_not_found`` until a human re-ingested.

These tests simulate snapshot loss (clear the in-process store AND
delete the materialised workspace, exactly what a redeploy on an
ephemeral filesystem does) and prove:

- search / task creation / reindex rebuild transparently from the
  persisted source and serve real results;
- a genuinely unreachable source yields the honest 503
  ``snapshot_unavailable`` state, not a 404;
- a repo that was never ingested still 404s;
- concurrent first touches rebuild single-flight (one clone);
- the architecture state-hash helper matches scan_repository, so a
  rebuild can be checked against the stored snapshot's hash.
"""

from __future__ import annotations

import shutil
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from apps.api.core import customer_repos
from apps.api.core.config import settings
from apps.api.core.customer_repos import IngestError
from apps.api.core.security import hash_api_key
from apps.api.main import create_app
from fastapi.testclient import TestClient

KEY_A = "am_acme_test-key-a"
HASHES = f"{hash_api_key(KEY_A)}"
PUBLIC = ["93.184.216.34"]
ALPHA_URL = "https://github.com/acme/alpha.git"

PASSWORD = "phase1-test-password-123"


def _public_resolver(_host: str) -> list[str]:
    return PUBLIC


class _Clone:
    """Counting fake clone; can be switched to failing mid-test."""

    def __init__(self) -> None:
        self.calls = 0
        self.fail = False
        self.delay = 0.0

    def __call__(self, url: str, dest: Path, _timeout: int) -> None:
        self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        if self.fail:
            raise IngestError(502, "Git clone failed for the supplied URL.")
        dest.mkdir(parents=True)
        (dest / "alpha.py").write_text(
            "def alpha_zebra():\n    return 1\n", encoding="utf-8"
        )


@pytest.fixture()
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    clone = _Clone()
    monkeypatch.setattr(settings, "api_key_hashes", HASHES)
    monkeypatch.setattr(settings, "customer_workspace_root", str(tmp_path / "ws"))
    monkeypatch.setattr(settings, "ingest_max_repo_bytes", 1024 * 1024)
    monkeypatch.setattr(customer_repos, "clone_repo", clone)
    monkeypatch.setattr(customer_repos, "_default_resolver", _public_resolver)
    app = create_app()
    return SimpleNamespace(app=app, client=TestClient(app), clone=clone, ws=tmp_path / "ws")


def _simulate_restart(env: Any) -> None:
    """Process memory and the ephemeral disk both go away; the
    persistent stores (registry + task store) survive."""
    env.app.state.customer_repos = {}
    shutil.rmtree(env.ws, ignore_errors=True)


def _ingest(env: Any) -> str:
    response = env.client.post(
        "/v1/repos/ingest", json={"git_url": ALPHA_URL}, headers={"X-API-Key": KEY_A}
    )
    assert response.status_code == 200, response.text
    return str(response.json()["repo_id"])


def _search(env: Any, repo_id: str) -> Any:
    return env.client.get(
        "/v1/search",
        params={"q": "alpha_zebra", "repo_id": repo_id},
        headers={"X-API-Key": KEY_A},
    )


# --- API-key surface: search -------------------------------------------------


def test_search_rebuilds_transparently_after_snapshot_loss(env: Any) -> None:
    repo_id = _ingest(env)
    assert _search(env, repo_id).json()["hits"]
    _simulate_restart(env)
    found = _search(env, repo_id)
    assert found.status_code == 200, found.text
    assert found.json()["hits"], "rebuild must serve real search hits"
    assert env.clone.calls == 2, "exactly one rebuild clone expected"


def test_search_unavailable_source_is_honest_503_not_404(env: Any) -> None:
    repo_id = _ingest(env)
    _simulate_restart(env)
    env.clone.fail = True
    found = _search(env, repo_id)
    assert found.status_code == 503, found.text
    assert "snapshot_unavailable" in found.json()["detail"]


def test_search_never_ingested_repo_still_404(env: Any) -> None:
    found = _search(env, "0" * 16)
    assert found.status_code == 404


# --- single-flight ------------------------------------------------------------


def test_concurrent_first_touch_rebuilds_single_flight(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clone = _Clone()
    clone.delay = 0.3
    monkeypatch.setattr(settings, "customer_workspace_root", str(tmp_path / "ws"))
    monkeypatch.setattr(customer_repos, "clone_repo", clone)
    monkeypatch.setattr(customer_repos, "_default_resolver", _public_resolver)
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(customer_repos={}, usage_store=None))
    )
    repo_id = customer_repos.repo_id_for_url(ALPHA_URL)
    results: list[Any] = []
    errors: list[BaseException] = []

    def _touch() -> None:
        try:
            results.append(
                customer_repos.ensure_repo_loaded(
                    request,  # type: ignore[arg-type]
                    customer_id="cust-1",
                    repo_id=repo_id,
                    git_url=ALPHA_URL,
                )
            )
        except BaseException as exc:  # noqa: BLE001 - collected for assertion
            errors.append(exc)

    threads = [threading.Thread(target=_touch) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors
    assert clone.calls == 1, "concurrent first touches must share one rebuild"
    assert len(results) == 4
    assert all(r is not None and r[1] for r in results), "every waiter sees the rebuild"
    assert all(r[0].root.is_dir() for r in results if r is not None)


# --- project/task surface: link-based resolution ------------------------------


@pytest.fixture()
def linked(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    clone = _Clone()
    monkeypatch.setattr(settings, "api_key_hashes", hash_api_key("am_env_key_for_tests"))
    monkeypatch.setattr(settings, "customer_workspace_root", str(tmp_path / "ws"))
    monkeypatch.setattr(customer_repos, "clone_repo", clone)
    monkeypatch.setattr(customer_repos, "_default_resolver", _public_resolver)
    app = create_app()
    client = TestClient(app)
    body = client.post(
        "/v1/auth/register", json={"email": "durability@example.com", "password": PASSWORD}
    ).json()
    token = body["access_token"]
    key = client.post(
        "/v1/auth/keys",
        json={"label": "durability"},
        headers={"Authorization": f"Bearer {token}"},
    ).json()["api_key"]
    headers = {"X-API-Key": key}
    project = client.post("/v1/projects", json={"name": "Alpha"}, headers=headers)
    assert project.status_code == 201, project.text
    project_id = project.json()["id"]
    link = client.post(
        f"/v1/projects/{project_id}/repositories/ingest",
        json={"git_url": ALPHA_URL},
        headers=headers,
    )
    assert link.status_code == 201, link.text
    session = client.post(
        "/v1/sessions", json={"project_id": project_id}, headers=headers
    )
    assert session.status_code == 201, session.text
    return SimpleNamespace(
        app=app,
        client=client,
        clone=clone,
        ws=tmp_path / "ws",
        headers=headers,
        project_id=project_id,
        link_id=link.json()["id"],
        session_id=session.json()["id"],
    )


def _create_task(env: Any) -> Any:
    return env.client.post(
        "/v1/tasks",
        json={
            "session_id": env.session_id,
            "repository_id": env.link_id,
            "description": "Annotate the alpha function",
        },
        headers=env.headers,
    )


def test_task_creation_rebuilds_after_snapshot_loss(linked: Any) -> None:
    _simulate_restart(linked)
    created = _create_task(linked)
    assert created.status_code == 202, created.text
    assert linked.clone.calls == 2, "one transparent rebuild clone expected"


def test_reindex_rebuilds_after_snapshot_loss(linked: Any) -> None:
    _simulate_restart(linked)
    response = linked.client.post(
        f"/v1/projects/{linked.project_id}/repositories/{linked.link_id}/reindex",
        headers=linked.headers,
    )
    assert response.status_code == 200, response.text
    assert response.json()["files_indexed"] == 1


def test_link_source_gone_reports_snapshot_unavailable(linked: Any) -> None:
    _simulate_restart(linked)
    linked.clone.fail = True
    created = _create_task(linked)
    assert created.status_code == 503, created.text
    assert created.json()["code"] == "snapshot_unavailable"


def test_search_falls_back_to_callers_own_link(
    linked: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repos ingested-and-linked before registry rows existed have no
    registry source; search must still heal via the owner's link."""
    _simulate_restart(linked)
    monkeypatch.setattr(customer_repos, "_registry_source", lambda *_a: None)
    repo_id = customer_repos.repo_id_for_url(ALPHA_URL)
    found = linked.client.get(
        "/v1/search",
        params={"q": "alpha_zebra", "repo_id": repo_id},
        headers=linked.headers,
    )
    assert found.status_code == 200, found.text
    assert found.json()["hits"]
    assert linked.clone.calls == 2


# --- architecture state hash ----------------------------------------------------


def test_repo_state_hash_matches_scan_and_detects_change(tmp_path: Path) -> None:
    from packages.code_intelligence.architecture import repo_state_hash, scan_repository

    (tmp_path / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    outcome = scan_repository(tmp_path)
    assert repo_state_hash(tmp_path) == outcome.repo_state_hash
    (tmp_path / "app.py").write_text("def add(a, b):\n    return a + b + 1\n", encoding="utf-8")
    assert repo_state_hash(tmp_path) != outcome.repo_state_hash
