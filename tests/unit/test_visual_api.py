"""Visual Testing Intelligence (Rev 2.0 Capability 6, T11) — API surface.

End to end through HTTP with the browser harness faked at its module
boundary (deterministic PNGs per URL — the real-browser path is
covered by test_visual_guard's local capture test):

- first run against a target → ``captured`` (no baseline yet),
- set-baseline designates it; a re-run diffs to 0% and ``passed``,
  with capture + diff artifacts downloadable by the owner,
- a run against a visibly different page, compared explicitly
  against that baseline, ``failed`` with a diff above threshold,
- no browser → the run records ``unavailable``, never a fake pass,
- loopback targets are refused with 422 before any run exists,
- cross-tenant access is 404 everywhere (ownership-as-404).
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import pytest
from apps.api.core import browser_harness
from apps.api.core.config import settings
from apps.api.main import create_app
from fastapi.testclient import TestClient
from PIL import Image

PASSWORD = "correct-horse" + "-battery-9!"


def _png(color: tuple[int, int, int], block: bool = False) -> bytes:
    image = Image.new("RGB", (1280, 800), color)
    if block:
        for x in range(100, 700):
            for y in range(100, 500):
                image.putpixel((x, y), (0, 0, 0))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


_PAGES = {
    "https://example.com/": _png((255, 255, 255)),
    "https://example.org/": _png((255, 255, 255), block=True),
}


def _fake_capture(url: str, *, width: int, height: int) -> bytes:
    return _PAGES[url]


@pytest.fixture()
def api_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    from apps.api.core.security import hash_api_key

    monkeypatch.setattr(settings, "api_key_hashes", hash_api_key("am_env_key_for_tests"))
    monkeypatch.setattr(settings, "customer_workspace_root", str(tmp_path / "ws"))
    monkeypatch.setattr(browser_harness, "_resolve_ips", lambda host: ["93.184.216.34"])
    monkeypatch.setattr(browser_harness, "validate_redirect_chain", lambda url: None)
    monkeypatch.setattr(browser_harness, "capture_screenshot", _fake_capture)
    return TestClient(create_app())


def _user_key(client: TestClient, email: str) -> str:
    body = client.post("/v1/auth/register", json={"email": email, "password": PASSWORD}).json()
    token = body["access_token"]
    key = client.post(
        "/v1/auth/keys",
        json={"label": "visual"},
        headers={"Authorization": f"Bearer {token}"},
    ).json()["api_key"]
    return str(key)


def _h(key: str) -> dict[str, str]:
    return {"X-API-Key": key}


def _project(client: TestClient, key: str) -> str:
    created = client.post("/v1/projects", json={"name": "Demo"}, headers=_h(key))
    assert created.status_code == 201, created.text
    return str(created.json()["id"])


def _run(client: TestClient, key: str, project_id: str, **body: Any) -> Any:
    payload: dict[str, Any] = {"target_url": "https://example.com/"}
    payload.update(body)
    return client.post(f"/v1/projects/{project_id}/visual-tests", json=payload, headers=_h(key))


def test_run_lifecycle_baseline_and_regression(api_client: TestClient) -> None:
    key = _user_key(api_client, "ada@example.com")
    project_id = _project(api_client, key)

    first = _run(api_client, key, project_id)
    assert first.status_code == 201, first.text
    run1 = first.json()
    assert run1["status"] == "captured"  # no baseline yet — honest, not "passed"
    assert run1["has_capture"] is True
    assert run1["diff_ratio"] is None

    capture = api_client.get(
        f"/v1/projects/{project_id}/visual-tests/{run1['id']}/artifacts/capture",
        headers=_h(key),
    )
    assert capture.status_code == 200
    assert capture.headers["content-type"] == "image/png"
    assert capture.content.startswith(b"\x89PNG")

    baseline = api_client.post(
        f"/v1/projects/{project_id}/visual-tests/{run1['id']}/set-baseline",
        headers=_h(key),
    )
    assert baseline.status_code == 200, baseline.text
    assert baseline.json()["is_baseline"] is True

    second = _run(api_client, key, project_id)
    run2 = second.json()
    assert run2["status"] == "passed"
    assert run2["diff_ratio"] == 0.0
    assert run2["baseline_run_id"] == run1["id"]
    assert run2["has_diff"] is True

    diff = api_client.get(
        f"/v1/projects/{project_id}/visual-tests/{run2['id']}/artifacts/diff",
        headers=_h(key),
    )
    assert diff.status_code == 200

    changed = _run(
        api_client,
        key,
        project_id,
        target_url="https://example.org/",
        baseline_run_id=run1["id"],
    )
    run3 = changed.json()
    assert run3["status"] == "failed"
    assert run3["diff_ratio"] is not None and run3["diff_ratio"] > run3["threshold"]

    listed = api_client.get(f"/v1/projects/{project_id}/visual-tests", headers=_h(key)).json()
    assert listed["total"] == 3

    detail = api_client.get(f"/v1/projects/{project_id}/visual-tests/{run3['id']}", headers=_h(key))
    assert detail.status_code == 200
    assert detail.json()["id"] == run3["id"]


def test_loopback_target_refused_before_any_run(api_client: TestClient) -> None:
    key = _user_key(api_client, "ada@example.com")
    project_id = _project(api_client, key)
    refused = _run(api_client, key, project_id, target_url="http://127.0.0.1:8000/")
    assert refused.status_code == 422
    assert refused.json()["code"] == "visual_target_blocked"
    listed = api_client.get(f"/v1/projects/{project_id}/visual-tests", headers=_h(key)).json()
    assert listed["total"] == 0


def test_unavailable_browser_records_honest_run(
    api_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _no_browser(url: str, *, width: int, height: int) -> bytes:
        raise browser_harness.BrowserUnavailable("no Chromium binary is available")

    monkeypatch.setattr(browser_harness, "capture_screenshot", _no_browser)
    key = _user_key(api_client, "ada@example.com")
    project_id = _project(api_client, key)
    created = _run(api_client, key, project_id)
    assert created.status_code == 201, created.text
    assert created.json()["status"] == "unavailable"
    assert created.json()["has_capture"] is False


def test_cross_tenant_is_404_everywhere(api_client: TestClient) -> None:
    key = _user_key(api_client, "ada@example.com")
    other = _user_key(api_client, "mallory@example.com")
    project_id = _project(api_client, key)
    run = _run(api_client, key, project_id).json()

    for method, suffix in (
        ("GET", f"/visual-tests/{run['id']}"),
        ("GET", f"/visual-tests/{run['id']}/artifacts/capture"),
        ("POST", f"/visual-tests/{run['id']}/set-baseline"),
        ("GET", "/visual-tests"),
    ):
        response = api_client.request(
            method, f"/v1/projects/{project_id}{suffix}", headers=_h(other)
        )
        assert response.status_code == 404, (method, suffix, response.text)


def test_unknown_task_link_is_404(api_client: TestClient) -> None:
    key = _user_key(api_client, "ada@example.com")
    project_id = _project(api_client, key)
    response = _run(api_client, key, project_id, task_id="no-such-task")
    assert response.status_code == 404
