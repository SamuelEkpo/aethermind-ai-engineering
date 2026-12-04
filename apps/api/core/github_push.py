"""Push-back to GitHub — the coding agent's opt-in pull-request flow.

Samuel (product owner) explicitly authorised this extension of the
agent on 2026-12-04. Previously the agent never wrote to GitHub; now
a customer may tick "Push result to GitHub as a pull request" on a
single agent run (default OFF), and only then does this module write
— under strict rails:

- **new branch only**: the patch is committed to a fresh branch
  ``aethermind/agent-<run id>`` created from the repo's default
  branch. This module never pushes to the default branch, never
  force-pushes (the ref update is a create/fast-forward with
  ``force: false``), and never merges the pull request;
- **API only**: writes go through the GitHub REST git-data API with
  the customer's stored Connect-GitHub token in the Authorization
  header. No clone is made, so the token never touches a git remote,
  a URL, argv, or disk;
- **one attempt per run**: failures are reported to the caller as a
  failed outcome with an honest reason (token lacks write access,
  organisation approval pending, branch protection, …) — the agent
  run itself still returns its patches;
- the token is never logged, never included in any returned field,
  and never written into the PR body.

Eligibility (a Connect-GitHub-ingested repo, connected token) is the
caller's job — see apps.api.routes.agent. This module assumes it is
handed a token and a repo the token can see, and reports whatever
GitHub actually does.
"""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass
from typing import Any

import httpx
import structlog

log = structlog.get_logger(__name__)

_API_BASE = "https://api.github.com"
_FULL_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_BRANCH_ATTEMPTS = 4  # base name, then -2, -3, -4 on collision


@dataclass(frozen=True)
class PushOutcome:
    status: str  # created | failed
    branch: str | None = None
    pr_url: str | None = None
    pr_number: int | None = None
    reason: str = ""


class _GitHubWriteError(Exception):
    """One GitHub API write/read failed; carries an honest reason."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _client(client: httpx.Client | None) -> httpx.Client:
    return client if client is not None else httpx.Client(timeout=30.0)


def _reason_for(status_code: int, action: str) -> str:
    if status_code == 403:
        return (
            f"GitHub refused to {action} (HTTP 403). The connected token may "
            "lack write access to this repository, or — for organisation-owned "
            "repos — the organisation may still need to approve the AetherMind "
            "Connect OAuth app."
        )
    if status_code == 404:
        return (
            f"GitHub returned 404 while trying to {action}. The repository or "
            "branch may have moved, or the connected token cannot see it."
        )
    if status_code == 422:
        return f"GitHub rejected the request to {action} (HTTP 422 — validation failed)."
    return f"GitHub request to {action} failed (HTTP {status_code})."


def _request(
    http: httpx.Client,
    access_token: str,
    method: str,
    path: str,
    *,
    action: str,
    json_body: dict[str, Any] | None = None,
) -> Any:
    try:
        response = http.request(
            method,
            f"{_API_BASE}{path}",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            json=json_body,
        )
    except httpx.HTTPError as exc:
        # repr(exc) can embed the URL but never the Authorization header.
        log.warning("github_push_request_failed", action=action, error=repr(exc))
        raise _GitHubWriteError(
            f"Could not reach GitHub to {action}. Please try again later."
        ) from exc
    if response.status_code >= 400:
        log.warning(
            "github_push_request_refused",
            action=action,
            status_code=response.status_code,
        )
        raise _GitHubWriteError(_reason_for(response.status_code, action))
    try:
        return response.json()
    except ValueError:
        return {}


def _validate_inputs(full_name: str, files: dict[str, str]) -> str | None:
    if not _FULL_NAME_RE.match(full_name):
        return "The repository name is not a valid GitHub owner/repo pair."
    for path in files:
        if path.startswith(("/", "\\")) or ".." in path.split("/"):
            return f"Refusing to push a patch with an unsafe file path: {path}"
    return None


def push_pull_request(
    access_token: str,
    *,
    full_name: str,
    files: dict[str, str],
    branch_base: str,
    title: str,
    body: str,
    client: httpx.Client | None = None,
) -> PushOutcome:
    """Commit ``files`` (path → final content) to a new branch and open a PR.

    ``files`` must be exactly the files the agent's validated patches
    change. Returns a PushOutcome; GitHub-side failures come back as
    ``status="failed"`` with a reason — this function raises only for
    programming errors, never for GitHub refusals.
    """
    invalid = _validate_inputs(full_name, files)
    if invalid is not None:
        return PushOutcome(status="failed", reason=invalid)
    if not files:
        return PushOutcome(status="failed", reason="There were no changed files to push.")

    http = _client(client)
    repo_path = f"/repos/{full_name}"
    try:
        repo = _request(http, access_token, "GET", repo_path, action="read the repository")
        default_branch = str(repo.get("default_branch") or "main")
        ref = _request(
            http,
            access_token,
            "GET",
            f"{repo_path}/git/ref/heads/{default_branch}",
            action="read the default branch",
        )
        base_sha = str(ref["object"]["sha"])
        commit = _request(
            http,
            access_token,
            "GET",
            f"{repo_path}/git/commits/{base_sha}",
            action="read the default branch commit",
        )
        base_tree = str(commit["tree"]["sha"])

        # Create the branch; a name collision (a re-run with the same
        # run id) gets a numeric suffix rather than a failure.
        branch: str | None = None
        last_error: _GitHubWriteError | None = None
        for attempt in range(_BRANCH_ATTEMPTS):
            candidate = branch_base if attempt == 0 else f"{branch_base}-{attempt + 1}"
            try:
                _request(
                    http,
                    access_token,
                    "POST",
                    f"{repo_path}/git/refs",
                    action="create the agent branch",
                    json_body={"ref": f"refs/heads/{candidate}", "sha": base_sha},
                )
                branch = candidate
                break
            except _GitHubWriteError as exc:
                last_error = exc
                if "422" not in exc.reason:
                    raise
        if branch is None:
            assert last_error is not None
            return PushOutcome(status="failed", reason=last_error.reason)

        tree_entries: list[dict[str, Any]] = []
        for path in sorted(files):
            blob = _request(
                http,
                access_token,
                "POST",
                f"{repo_path}/git/blobs",
                action="upload a patched file",
                json_body={
                    "content": base64.b64encode(files[path].encode("utf-8")).decode("ascii"),
                    "encoding": "base64",
                },
            )
            tree_entries.append(
                {"path": path, "mode": "100644", "type": "blob", "sha": str(blob["sha"])}
            )
        tree = _request(
            http,
            access_token,
            "POST",
            f"{repo_path}/git/trees",
            action="create the commit tree",
            json_body={"base_tree": base_tree, "tree": tree_entries},
        )
        new_commit = _request(
            http,
            access_token,
            "POST",
            f"{repo_path}/git/commits",
            action="create the commit",
            json_body={"message": title, "tree": str(tree["sha"]), "parents": [base_sha]},
        )
        _request(
            http,
            access_token,
            "PATCH",
            f"{repo_path}/git/refs/heads/{branch}",
            action="point the agent branch at the commit",
            json_body={"sha": str(new_commit["sha"]), "force": False},
        )
        pr = _request(
            http,
            access_token,
            "POST",
            f"{repo_path}/pulls",
            action="open the pull request",
            json_body={"title": title, "head": branch, "base": default_branch, "body": body},
        )
    except _GitHubWriteError as exc:
        return PushOutcome(status="failed", reason=exc.reason)
    except (KeyError, TypeError, AttributeError) as exc:
        log.warning("github_push_malformed_response", error=repr(exc))
        return PushOutcome(
            status="failed",
            reason="GitHub returned an unexpected response during the push.",
        )

    pr_url = str(pr.get("html_url") or "") or None
    pr_number = pr.get("number") if isinstance(pr.get("number"), int) else None
    log.info(
        "github_push_pr_created",
        repo=full_name,
        branch=branch,
        pr_url=pr_url,
        files=len(files),
    )
    return PushOutcome(status="created", branch=branch, pr_url=pr_url, pr_number=pr_number)


__all__ = ["PushOutcome", "push_pull_request"]
