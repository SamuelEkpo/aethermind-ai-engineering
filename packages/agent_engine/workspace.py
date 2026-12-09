"""Phase 2 managed workspaces and Engineering Checkpoints.

A task that applies changes works on a **managed materialisation**:
the ingested snapshot (the index's file contents — exactly the
content the indexer accepted, so secret-bearing files excluded at
ingest never appear) written out under the API's workspace area at
``<workspace_root>/task_workspaces/<owner>/<task_id>/``. It is never
the user's live tree, and it is per-task, so one task's applied
changes cannot contaminate another task's snapshot or the shared
ingested clone.

Checkpoints (Samuel's backlog, Phase 1–2; Architecture Revision 2.0
§2): before any approved modification is applied, the workspace's
full tree is snapshotted to
``<workspace_root>/task_checkpoints/<owner>/<task_id>/<checkpoint_id>/``
with a per-file SHA-256 manifest. Restore — itself an approval-gated
P2 action executed only by the executor under a consumed approval —
is **per-file, per-change-set**: only the files of the change set
the checkpoint protected are returned to their checkpoint content.
AetherMind never uses ``git reset --hard`` or any wholesale
destructive reset as a rollback mechanism (Rev 2.0, verbatim rule):
unrelated work elsewhere in the tree — including files changed or
added after the checkpoint, outside the change set — is preserved
exactly as it is. Restored files are verified hash-by-hash against
the manifest before the store records the restore.

Path safety: every relative path is resolved inside its root before
any read or write; anything escaping the root fails closed.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import shutil
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from apps.api.core.agent import apply_diff, parse_unified_diff
from apps.api.core.customer_repos import IngestedRepo
from apps.api.core.task_store import (
    CheckpointRecord,
    FileChangeRecord,
    PlanRecord,
    TaskRecord,
    TaskStore,
    TaskWorkspaceRecord,
)

WORKSPACES_DIRNAME = "task_workspaces"
CHECKPOINTS_DIRNAME = "task_checkpoints"


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class WorkspaceError(Exception):
    """A workspace operation failed closed; nothing was half-applied."""


def _safe_join(root: Path, relative: str) -> Path:
    candidate = (root / relative).resolve()
    resolved_root = root.resolve()
    if candidate != resolved_root and resolved_root not in candidate.parents:
        raise WorkspaceError(f"path escapes the workspace root: {relative}")
    return candidate


def tree_hashes(root: Path) -> dict[str, str]:
    """SHA-256 of every file under ``root``, keyed by relative path."""
    hashes: dict[str, str] = {}
    if not root.is_dir():
        return hashes
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            relative = path.relative_to(root).as_posix()
            hashes[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def read_tree(root: Path) -> dict[str, str]:
    """Every UTF-8-decodable file under ``root`` as {relative: text}."""
    contents: dict[str, str] = {}
    if not root.is_dir():
        return contents
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            try:
                contents[path.relative_to(root).as_posix()] = path.read_text(
                    encoding="utf-8"
                )
            except (UnicodeDecodeError, OSError):
                continue
    return contents


def _write_tree(root: Path, contents: dict[str, str]) -> None:
    for relative, text in contents.items():
        target = _safe_join(root, relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


def materialise_workspace(
    store: TaskStore,
    *,
    task: TaskRecord,
    repo: IngestedRepo,
    workspace_root: str | Path,
    fresh: bool = False,
) -> TaskWorkspaceRecord:
    """Write the snapshot out as this task's managed workspace.

    Idempotent per task: an existing materialisation is reused (a
    task's later executions — e.g. a restore — work on the same
    tree). With ``fresh=True`` the tree is re-materialised from the
    snapshot: used when a superseding plan executes after an earlier
    plan already applied changes, since the new plan's patches are
    written against the snapshot. Nothing is lost by the reset — the
    earlier applied state is preserved in its checkpoint snapshot.
    Contents come from the index snapshot via the Phase 1 machinery,
    never from a fresh read of any user tree.
    """
    from apps.api.core.agent import file_contents_from_index

    existing = store.get_workspace(task.owner_user_id, task.id)
    base = Path(workspace_root)
    relative = f"{WORKSPACES_DIRNAME}/{task.owner_user_id}/{task.id}"
    root = base / relative
    if existing is not None and root.is_dir() and not fresh:
        return existing
    contents = file_contents_from_index(repo.index)
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    _write_tree(root, contents)
    if existing is not None:
        store.set_workspace_status(existing.id, "materialised")
        refreshed = store.get_workspace(task.owner_user_id, task.id)
        assert refreshed is not None
        return refreshed
    now = _now_iso()
    return store.create_workspace(
        {
            "id": str(uuid.uuid4()),
            "task_id": task.id,
            "project_id": task.project_id,
            "owner_user_id": task.owner_user_id,
            "path": relative,
            "status": "materialised",
            "created_at": now,
            "updated_at": now,
        }
    )


def workspace_path(workspace_root: str | Path, record: TaskWorkspaceRecord) -> Path:
    return Path(workspace_root) / record.path


def create_checkpoint(
    store: TaskStore,
    *,
    task: TaskRecord,
    plan: PlanRecord,
    workspace: TaskWorkspaceRecord,
    workspace_root: str | Path,
) -> CheckpointRecord:
    """Snapshot the workspace's full current tree + hash manifest."""
    base = Path(workspace_root)
    root = workspace_path(base, workspace)
    contents = read_tree(root)
    checkpoint_id = str(uuid.uuid4())
    relative = (
        f"{CHECKPOINTS_DIRNAME}/{task.owner_user_id}/{task.id}/{checkpoint_id}"
    )
    storage = base / relative
    if storage.exists():
        shutil.rmtree(storage)
    storage.mkdir(parents=True)
    _write_tree(storage, contents)
    manifest = [
        {
            "path": path,
            "sha256": _sha256_text(contents[path]),
            "size": len(contents[path].encode("utf-8")),
        }
        for path in sorted(contents)
    ]
    manifest_hash = hashlib.sha256(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return store.create_checkpoint(
        task=task,
        values={
            "id": checkpoint_id,
            "task_id": task.id,
            "plan_id": plan.id,
            "project_id": task.project_id,
            "owner_user_id": task.owner_user_id,
            "workspace_id": workspace.id,
            "storage_path": relative,
            "manifest_json": json.dumps(manifest, sort_keys=True),
            "manifest_hash": manifest_hash,
            "status": "active",
            "created_at": _now_iso(),
            "restored_at": None,
        },
    )


def compare_checkpoint(
    checkpoint: CheckpointRecord, *, workspace_root: str | Path, workspace: TaskWorkspaceRecord
) -> dict[str, Any]:
    """Diff the live workspace tree against a checkpoint manifest."""
    current = tree_hashes(workspace_path(workspace_root, workspace))
    manifest = {entry["path"]: entry["sha256"] for entry in checkpoint.manifest()}
    changed = sorted(p for p in manifest if p in current and current[p] != manifest[p])
    added = sorted(p for p in current if p not in manifest)
    removed = sorted(p for p in manifest if p not in current)
    return {
        "checkpoint_id": checkpoint.id,
        "manifest_hash": checkpoint.manifest_hash,
        "changed": changed,
        "added": added,
        "removed": removed,
        "unchanged": len(manifest) - len(changed) - len(removed),
    }


def restore_checkpoint_tree(
    *,
    checkpoint: CheckpointRecord,
    workspace: TaskWorkspaceRecord,
    workspace_root: str | Path,
    change_paths: list[str],
) -> tuple[list[str], list[str]]:
    """Restore ONLY the change set's files from the checkpoint.

    Per-file, per-change-set rollback (Rev 2.0): each path in
    ``change_paths`` is returned to its checkpoint content (or
    removed, if the change set created it after the checkpoint);
    every other file in the tree is left exactly as it is, so
    unrelated uncommitted work outside the change set survives a
    restore. No git commands are involved at any point.

    Returns (restored_files, removed_files). Raises WorkspaceError
    before touching the tree if the snapshot entries for the change
    set are missing or corrupt, and after the restore if a restored
    file does not hash-match the manifest.
    """
    base = Path(workspace_root)
    root = workspace_path(base, workspace)
    storage = base / checkpoint.storage_path
    expected = {entry["path"]: entry["sha256"] for entry in checkpoint.manifest()}
    snapshot = read_tree(storage)
    targets = sorted(set(change_paths))
    for path in targets:
        if path in expected and (
            path not in snapshot or _sha256_text(snapshot[path]) != expected[path]
        ):
            raise WorkspaceError(
                f"checkpoint snapshot corrupt for {path}; restore refused"
            )
    before = tree_hashes(root)
    restored: list[str] = []
    removed: list[str] = []
    for path in targets:
        target = _safe_join(root, path)
        if path in expected:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(snapshot[path], encoding="utf-8")
            if before.get(path) != expected[path]:
                restored.append(path)
        elif target.is_file():
            # The change set created this file after the checkpoint.
            target.unlink()
            removed.append(path)
    after = tree_hashes(root)
    for path in targets:
        if path in expected and after.get(path) != expected[path]:
            raise WorkspaceError(
                f"restored file {path} does not match the checkpoint manifest"
            )
        if path not in expected and path in after:
            raise WorkspaceError(f"file {path} should have been removed by the restore")
    return restored, removed


def apply_changes(
    *,
    workspace: TaskWorkspaceRecord,
    workspace_root: str | Path,
    changes: list[FileChangeRecord],
    snapshot_contents: dict[str, str],
) -> dict[str, str]:
    """Apply approved FileChanges to the workspace; return real diffs.

    Fail-closed, all-or-nothing: every change's base is checked
    against both the workspace's current bytes and the snapshot the
    plan was validated on, and every diff must apply cleanly in
    memory, before a single file is written. Returns
    {file_path: real unified diff measured after application}.
    """
    root = workspace_path(workspace_root, workspace)
    new_contents: dict[str, str] = {}
    for change in changes:
        if change.file_path in new_contents:
            base_content = new_contents[change.file_path]
        else:
            target = _safe_join(root, change.file_path)
            if not target.is_file():
                raise WorkspaceError(
                    f"{change.file_path}: file missing from the workspace"
                )
            base_content = target.read_text(encoding="utf-8")
        expected_base = snapshot_contents.get(change.file_path)
        if expected_base is None:
            raise WorkspaceError(
                f"{change.file_path}: not present in the ingested snapshot"
            )
        if _sha256_text(base_content) != _sha256_text(expected_base):
            raise WorkspaceError(
                f"{change.file_path}: workspace content no longer matches the "
                "snapshot the approved plan was based on; change refused"
            )
        parsed = parse_unified_diff(change.diff)
        if parsed is None or parsed.file != change.file_path:
            raise WorkspaceError(f"{change.file_path}: stored diff does not parse")
        applied = apply_diff(base_content, parsed)
        if applied is None:
            raise WorkspaceError(
                f"{change.file_path}: diff does not apply to the current content"
            )
        new_contents[change.file_path] = applied
    real_diffs: dict[str, str] = {}
    for path, new_text in new_contents.items():
        old_text = snapshot_contents[path]
        real_diffs[path] = "".join(
            difflib.unified_diff(
                old_text.splitlines(keepends=True),
                new_text.splitlines(keepends=True),
                fromfile=f"a/{path}",
                tofile=f"b/{path}",
            )
        )
    _write_tree(root, new_contents)
    return real_diffs


__all__ = [
    "CHECKPOINTS_DIRNAME",
    "WORKSPACES_DIRNAME",
    "WorkspaceError",
    "apply_changes",
    "compare_checkpoint",
    "create_checkpoint",
    "materialise_workspace",
    "read_tree",
    "restore_checkpoint_tree",
    "tree_hashes",
    "workspace_path",
]
