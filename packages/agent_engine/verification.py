"""Verification support (Technical Spec V3 §10.3).

Builds the proposed-state file map for the broker: the ingested
snapshot with the plan's proposed diffs applied **in memory only**.
Nothing is written to any workspace — applying patches to a real
tree is Phase 2. If the patch set no longer applies cleanly as a
whole, verification cannot run and the caller records that honestly.
"""

from __future__ import annotations

from apps.api.core.agent import (
    PatchProposal,
    changed_file_contents,
    file_contents_from_index,
)
from apps.api.core.customer_repos import IngestedRepo
from apps.api.core.task_store import FileChangeRecord


def proposed_file_map(
    repo: IngestedRepo, changes: list[FileChangeRecord]
) -> dict[str, str] | None:
    """Full file map with the proposed changes applied in memory."""
    proposals = [
        PatchProposal(file=change.file_path, diff=change.diff, explanation="")
        for change in changes
        if change.status in ("proposed", "approved")
    ]
    if not proposals:
        return file_contents_from_index(repo.index)
    changed = changed_file_contents(repo.index, proposals)
    if changed is None:
        return None
    merged = file_contents_from_index(repo.index)
    merged.update(changed)
    return merged


__all__ = ["proposed_file_map"]
