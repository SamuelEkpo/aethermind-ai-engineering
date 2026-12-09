"""Visual test run orchestration (Rev 2.0 Capability 6, T11).

One run: validate the target (SSRF guard in
:mod:`apps.api.core.browser_harness`), capture a screenshot through
the fail-closed browser harness, store the PNG as an artifact on disk
under ``<workspace_root>/visual_artifacts/<owner>/<project>/<run>/``
(metadata in the ``visual_test_runs`` row, bytes on disk — the
checkpoint storage pattern), then, when a baseline exists for the
same (project, target, viewport), diff against it and record the
metrics plus a highlight artifact.

Honesty rules, inherited from the sandbox story: no browser →
``unavailable``; capture failure → ``error``; no baseline →
``captured`` (a capture exists, no comparison was possible). A run is
only ever ``passed``/``failed`` when a real diff was computed.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog
from packages.agent_engine.visual_diff import diff_pngs

from apps.api.core import browser_harness
from apps.api.core.task_store import TaskStore, VisualTestRunRecord

log = structlog.get_logger(__name__)

VIEWPORTS: dict[str, tuple[int, int]] = {
    "desktop": (1280, 800),
    "laptop": (1440, 900),
    "tablet": (768, 1024),
    "mobile": (390, 844),
}

DEFAULT_THRESHOLD = 0.01


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def artifact_root(workspace_root: str | Path) -> Path:
    return Path(workspace_root) / "visual_artifacts"


def artifact_path(workspace_root: str | Path, relative: str) -> Path | None:
    """Resolve a stored artifact ref inside the artifact root only."""
    root = artifact_root(workspace_root).resolve()
    candidate = (root / relative).resolve()
    if candidate != root and root not in candidate.parents:
        return None
    return candidate


def run_visual_test(
    store: TaskStore,
    *,
    owner_user_id: str,
    project_id: str,
    target_url: str,
    viewport: str,
    width: int,
    height: int,
    threshold: float,
    workspace_root: str | Path,
    task_id: str | None = None,
    test_run_id: str | None = None,
    baseline_run_id: str | None = None,
) -> VisualTestRunRecord:
    """Execute one visual test run end to end and persist its outcome.

    Target validation happens before the row is created and raises
    :class:`browser_harness.VisualTargetError` — a refused target is
    a client error, not a run.
    """
    browser_harness.validate_target_url(target_url)
    browser_harness.validate_redirect_chain(target_url)

    run_id = str(uuid.uuid4())
    now = _now_iso()
    store.create_visual_run(
        {
            "id": run_id,
            "project_id": project_id,
            "owner_user_id": owner_user_id,
            "task_id": task_id,
            "test_run_id": test_run_id,
            "target_url": target_url,
            "viewport": viewport,
            "viewport_width": width,
            "viewport_height": height,
            "status": "running",
            "is_baseline": 0,
            "baseline_run_id": None,
            "diff_ratio": None,
            "threshold": threshold,
            "capture_path": None,
            "diff_path": None,
            "error": None,
            "created_at": now,
            "finished_at": None,
        }
    )

    def _finish(values: dict[str, Any]) -> VisualTestRunRecord:
        values["finished_at"] = _now_iso()
        store.update_visual_run(owner_user_id, run_id, values)
        updated = store.get_visual_run(owner_user_id, run_id)
        assert updated is not None
        return updated

    try:
        png = browser_harness.capture_screenshot(target_url, width=width, height=height)
    except browser_harness.BrowserUnavailable as exc:
        log.info("visual_run_unavailable", run_id=run_id, reason=str(exc))
        return _finish({"status": "unavailable", "error": str(exc)})
    except Exception as exc:  # capture failure is a run outcome, not a 500
        log.info("visual_run_capture_failed", run_id=run_id, error=str(exc))
        return _finish({"status": "error", "error": str(exc)[:1000]})

    relative_dir = f"{owner_user_id}/{project_id}/{run_id}"
    run_dir = artifact_root(workspace_root) / relative_dir
    run_dir.mkdir(parents=True, exist_ok=True)
    capture_rel = f"{relative_dir}/capture.png"
    (run_dir / "capture.png").write_bytes(png)

    # An explicit baseline run wins (comparing two different pages is
    # the regression-hunting case); otherwise the designated baseline
    # for this (project, target, viewport) applies.
    baseline: VisualTestRunRecord | None = None
    if baseline_run_id is not None:
        candidate = store.get_visual_run(owner_user_id, baseline_run_id)
        if candidate is not None and candidate.project_id == project_id:
            baseline = candidate
    if baseline is None:
        baseline = store.get_visual_baseline(
            owner_user_id, project_id, target_url=target_url, viewport=viewport
        )
    if baseline is not None and baseline.id == run_id:
        baseline = None
    if baseline is None or baseline.capture_path is None:
        return _finish({"status": "captured", "capture_path": capture_rel})

    baseline_file = artifact_path(workspace_root, baseline.capture_path)
    if baseline_file is None or not baseline_file.is_file():
        return _finish(
            {
                "status": "captured",
                "capture_path": capture_rel,
                "baseline_run_id": baseline.id,
                "error": "baseline artifact is missing on disk; no comparison was made",
            }
        )
    result = diff_pngs(baseline_file.read_bytes(), png, threshold=threshold)
    diff_rel = f"{relative_dir}/diff.png"
    (run_dir / "diff.png").write_bytes(result.diff_image_png)
    return _finish(
        {
            "status": "passed" if result.passed else "failed",
            "capture_path": capture_rel,
            "diff_path": diff_rel,
            "baseline_run_id": baseline.id,
            "diff_ratio": result.diff_ratio,
        }
    )


__all__ = [
    "DEFAULT_THRESHOLD",
    "VIEWPORTS",
    "artifact_path",
    "artifact_root",
    "run_visual_test",
]
