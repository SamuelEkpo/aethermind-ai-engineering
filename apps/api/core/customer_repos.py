"""Customer repository ingestion (market-sale MVP).

Flow: an authenticated customer submits a *public* https git URL
(``POST /v1/repos/ingest``). The repository is cloned (shallow) into an
isolated workspace named by the caller's API-key id, its size is checked,
``.git`` is removed, and a :class:`RepoIndex` is built from it. The index
is stored per customer, so ``GET /v1/search?repo_id=...`` can only ever
search repositories the same key ingested — per-key isolation is by
construction (the store is a dict keyed first by customer id).

Protections (this endpoint takes a user-supplied URL, so it is an SSRF
surface by design and is treated as one):

- https only; no credentials in the URL (``user:pass@host`` is rejected);
- host must not be ``localhost`` or a ``.local``/``.internal`` name;
- the host is resolved before cloning and *every* resolved address must
  be a public IP — private, loopback, link-local, reserved, multicast and
  unspecified addresses are rejected;
- shallow clone (``--depth 1``), terminal prompts disabled, bounded by a
  timeout; total cloned size is capped and oversize workspaces are
  deleted;
- files containing detected secrets are never indexed (``RepoIndex``
  already guarantees this).

Known remaining risks, documented rather than hidden: DNS rebinding
between the resolve check and git's own resolution (TOCTOU) is not fully
eliminated by this MVP — the production hardening is to clone through an
egress proxy / resolved-IP pinning. Private repositories (designed in
docs/private-repos.md, not shipped), uploaded archives and webhook
re-indexing are out of scope.

Restart persistence (final stage): ingested repos are recorded in the
persistent store (registry + serialised index in Postgres — see
apps/api/core/persistence.py) and in a per-customer disk registry
(``registry.json`` next to the saved index), and are restored at
startup by apps.api.main without customer action.

Snapshot durability (hardening item 6): the boot-time restore is only
a warm-up. The materialised clone lives on local disk, which is
ephemeral on the production host, and project ingest-and-link
originally never wrote a registry row at all — so after a restart a
repo whose *link record* persisted could still 404 as "not loaded".
The durable seam is therefore lazy and lives here:
:func:`ensure_repo_loaded` treats a snapshot as loaded only when its
materialised tree is actually on disk, and on a miss rebuilds it from
the persisted source (the project link record's git URL, else the
persistent registry, else the disk registry) — re-clone + re-index
through the same protections as a fresh ingest. Boot-time eager
rebuild of every repo is deliberately NOT done (free-tier cold
start); first touch pays the clone cost once. Rebuilds are
single-flight per (customer, repo): concurrent first touches share
one clone, never a corrupt half-index. A persisted source that can
no longer be cloned raises :class:`SnapshotUnavailable` — an honest
503 state, never a bare 404 pretending the repo was never linked and
never fabricated index content.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import structlog
from fastapi import HTTPException, Request
from packages.code_intelligence import RepoIndex

from apps.api.core.config import settings
from apps.api.core.security import hash_api_key, key_id_for_hash

log = structlog.get_logger(__name__)

Resolver = Callable[[str], list[str]]
CloneFn = Callable[[str, Path, int], None]


class IngestError(HTTPException):
    """An ingestion failure with a client-facing status code and detail."""


class SnapshotUnavailable(IngestError):
    """A persisted repo record exists, but its snapshot cannot be rebuilt.

    Raised by :func:`ensure_repo_loaded` when the recorded source is
    genuinely unreachable (repo deleted, access lost, clone refused).
    Carries 503 + a specific reason so routes can surface the honest
    ``snapshot_unavailable`` state instead of a 404 that pretends the
    repository was never ingested/linked.
    """

    def __init__(self, detail: str) -> None:
        super().__init__(503, detail)


def _default_resolver(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    return sorted({str(info[4][0]) for info in infos})


def validate_git_url(url: str, *, resolver: Resolver = _default_resolver) -> str:
    """Validate a customer-supplied git URL; return it unchanged or raise 400."""
    url = url.strip()
    parts = urlsplit(url)
    if parts.scheme != "https":
        raise IngestError(400, "Only https:// git URLs are accepted.")
    if parts.username or parts.password:
        raise IngestError(400, "Credentials must not be embedded in the git URL.")
    host = (parts.hostname or "").lower()
    if not host:
        raise IngestError(400, "Git URL has no host.")
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise IngestError(400, "Git URL host is not a public host.")
    try:
        addresses = resolver(host)
    except OSError as exc:
        raise IngestError(400, f"Git URL host could not be resolved: {host}") from exc
    if not addresses:
        raise IngestError(400, f"Git URL host could not be resolved: {host}")
    for raw in addresses:
        try:
            ip = ipaddress.ip_address(raw)
        except ValueError as exc:
            raise IngestError(400, f"Git URL host resolved to an unusable address: {host}") from exc
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            raise IngestError(400, "Git URL host resolves to a non-public address.")
    return url


def repo_id_for_url(url: str) -> str:
    """Stable short id for a repository URL (not secret; safe to return)."""
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]


def customer_id_for_request(request: Request) -> str:
    """The caller's isolation identity.

    With auth enabled the middleware has already set
    ``request.state.api_key_id``. In the explicit auth-disabled dev mode
    there is no verified identity, so fall back to the hash of any
    presented key (still isolating distinct callers) or a single shared
    ``local-dev`` bucket — that mode is never a production configuration.
    """
    key_id = getattr(request.state, "api_key_id", None)
    if key_id:
        return str(key_id)
    presented = request.headers.get("X-API-Key")
    if presented:
        return key_id_for_hash(hash_api_key(presented))
    return "local-dev"


def validate_github_url(url: str) -> str:
    """Validate a github.com URL for an *authenticated* clone.

    Used by the Connect-GitHub flow (docs/private-repos.md): the host
    is pinned to github.com exactly, so no DNS/public-IP check is
    needed and the customer's token can only ever be sent to GitHub.
    Credentials in the URL are still rejected — the token travels via
    environment, never the URL.
    """
    url = url.strip()
    parts = urlsplit(url)
    if parts.scheme != "https":
        raise IngestError(400, "Only https:// git URLs are accepted.")
    if parts.username or parts.password:
        raise IngestError(400, "Credentials must not be embedded in the git URL.")
    if (parts.hostname or "").lower() != "github.com":
        raise IngestError(400, "Authenticated ingestion only supports github.com.")
    if len(parts.path.strip("/").split("/")) < 2:
        raise IngestError(400, "Git URL does not name a repository.")
    return url


def github_auth_env(access_token: str) -> dict[str, str]:
    """Environment that hands git the token WITHOUT argv or URL exposure.

    git reads ``http.https://github.com/.extraheader`` from
    GIT_CONFIG_* environment variables, so the credential never
    appears in the process argument list (visible via ``ps``), never
    in the clone URL, and is never written to disk or the registry.
    """
    import base64

    basic = base64.b64encode(f"x-access-token:{access_token}".encode()).decode("ascii")
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
        "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}",
    }


# Environment a git child process actually needs (audit finding:
# clone_repo used to inherit the FULL process environment — every
# platform secret — into the git subprocess). Git itself is trusted
# and a clone executes no repo code, but the build runner already
# demonstrates the whitelist pattern; this is the same defence in
# depth. Proxy variables are kept deliberately: hosted runtimes may
# route egress through them, and they are configuration, not secrets.
_GIT_ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "TMPDIR",
    "SYSTEMROOT",  # Windows git; harmless elsewhere
    "http_proxy",
    "https_proxy",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "no_proxy",
    "NO_PROXY",
)


def _git_env(env_extra: dict[str, str] | None) -> dict[str, str]:
    env = {name: os.environ[name] for name in _GIT_ENV_ALLOWLIST if name in os.environ}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.update(env_extra or {})
    return env


def clone_repo(
    url: str,
    dest: Path,
    timeout_seconds: int,
    *,
    env_extra: dict[str, str] | None = None,
    max_bytes: int | None = None,
) -> None:
    """Shallow-clone ``url`` into ``dest``; raise IngestError on failure.

    When ``max_bytes`` is given the growing clone is polled and
    killed the moment it exceeds the cap (audit finding: the size
    limit used to be checked only after the clone finished, so disk
    use during the clone was bounded by nothing but the timeout).
    The post-clone check in :func:`ingest_repo` still applies.
    """
    env = _git_env(env_extra)
    try:
        proc = subprocess.Popen(
            ["git", "clone", "--depth", "1", "--single-branch", "--", url, str(dest)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
    except OSError as exc:
        raise IngestError(502, "Git clone could not be started.") from exc
    deadline = time.monotonic() + timeout_seconds
    stderr = ""
    while True:
        try:
            _, stderr = proc.communicate(timeout=0.5)
            break
        except subprocess.TimeoutExpired:
            if time.monotonic() > deadline:
                proc.kill()
                proc.communicate()
                raise IngestError(504, f"Git clone timed out after {timeout_seconds}s.") from None
            if max_bytes is not None and dest.exists() and _dir_size_bytes(dest) > max_bytes:
                proc.kill()
                proc.communicate()
                log.warning("customer_repo_clone_over_cap", limit=max_bytes)
                raise IngestError(
                    413, f"Repository exceeds the {max_bytes}-byte size limit."
                ) from None
    if proc.returncode != 0:
        detail = (stderr or "git clone failed").strip().splitlines()
        log.warning("customer_repo_clone_failed", error=detail[-1] if detail else "unknown")
        raise IngestError(502, "Git clone failed for the supplied URL.")


# Identity reference to the genuine clone_repo, captured before any
# test double can replace the module attribute: ingest_repo uses it
# to decide whether the resolved clone function accepts the
# max_bytes kwarg (the real one) or the plain 3-arg shape (doubles).
_REAL_CLONE_REPO = clone_repo


def _dir_size_bytes(root: Path) -> int:
    return sum(p.stat().st_size for p in root.rglob("*") if p.is_file() and not p.is_symlink())


@dataclass
class IngestedRepo:
    repo_id: str
    git_url: str
    root: Path
    size_bytes: int
    index: RepoIndex
    # "public" (anonymous URL ingest) or "github" (Connect-GitHub
    # ingest). Only "github" repos may be pushed back to GitHub by the
    # agent's opt-in PR flow — see apps.api.core.github_push.
    source: str = "public"


def get_customer_store(request: Request) -> dict[str, dict[str, IngestedRepo]]:
    store = getattr(request.app.state, "customer_repos", None)
    if store is None:
        store = {}
        request.app.state.customer_repos = store
    return store


def ingest_repo(
    *,
    git_url: str,
    customer_id: str,
    workspace_root: str | Path,
    max_repo_bytes: int,
    clone_timeout_seconds: int,
    clone_fn: CloneFn | None = None,
    resolver: Resolver | None = None,
    auth_env: dict[str, str] | None = None,
    source: str = "public",
) -> IngestedRepo:
    """Clone, size-check and index one customer repository.

    ``clone_fn``/``resolver`` default to the module-level functions,
    resolved at call time so tests can substitute fakes. When
    ``auth_env`` is given (Connect-GitHub flow), the URL must be a
    github.com URL and the clone runs with those extra environment
    variables (the credential channel — see :func:`github_auth_env`);
    the stored registry URL stays the clean, credential-free URL.
    """
    clone_fn = clone_fn or clone_repo
    resolver = resolver or _default_resolver
    if auth_env is not None:
        url = validate_github_url(git_url)

        def _authed_clone(u: str, d: Path, t: int) -> None:
            if clone_repo is _REAL_CLONE_REPO:
                clone_repo(u, d, t, env_extra=auth_env, max_bytes=max_repo_bytes)
            else:  # test double with the plain signature
                clone_repo(u, d, t, env_extra=auth_env)

        clone_fn = _authed_clone
    else:
        url = validate_git_url(git_url, resolver=resolver)
        if clone_fn is _REAL_CLONE_REPO:
            # The genuine clone gets the size cap DURING the clone,
            # not just after it. (Identity check: test doubles that
            # replace the module attribute keep the plain 3-arg call
            # shape, and the post-clone check below still bounds the
            # real thing if this is ever bypassed.)
            def _capped_clone(u: str, d: Path, t: int) -> None:
                clone_repo(u, d, t, max_bytes=max_repo_bytes)

            clone_fn = _capped_clone
    repo_id = repo_id_for_url(url)
    customer_dir = Path(workspace_root) / customer_id
    dest = customer_dir / repo_id
    customer_dir.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        shutil.rmtree(dest)
    try:
        clone_fn(url, dest, clone_timeout_seconds)
        size = _dir_size_bytes(dest)
        if size > max_repo_bytes:
            raise IngestError(
                413,
                f"Repository is {size} bytes, over the {max_repo_bytes}-byte limit.",
            )
        git_dir = dest / ".git"
        if git_dir.exists():
            shutil.rmtree(git_dir)
        index = RepoIndex.build(dest)
        if index.stats.files_indexed == 0:
            raise IngestError(422, "Repository contained no indexable files.")
    except BaseException:
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        raise
    index.save(customer_dir / f"{repo_id}.index.json")
    _update_disk_registry(
        customer_dir,
        repo_id=repo_id,
        git_url=url,
        size_bytes=size,
        files_indexed=index.stats.files_indexed,
        chunks=index.stats.chunks,
        source=source,
    )
    log.info(
        "customer_repo_ingested",
        customer_id=customer_id,
        repo_id=repo_id,
        files_indexed=index.stats.files_indexed,
        chunks=index.stats.chunks,
        size_bytes=size,
        source=source,
    )
    return IngestedRepo(
        repo_id=repo_id, git_url=url, root=dest, size_bytes=size, index=index, source=source
    )


# --- restart persistence (disk layer) --------------------------------------
#
# The database registry (apps/api/core/persistence.py) is the primary
# persistence layer in production. This disk layer is the fallback for
# deployments without a database (and a cache alongside it): each
# customer directory carries a registry.json next to the saved index
# files, so a restart on the same filesystem restores every ingested
# repo without re-cloning. On hosts with an ephemeral filesystem
# (e.g. Render free tier) the disk layer alone does not survive a
# restart — that is exactly what the database layer is for.

_REGISTRY_FILENAME = "registry.json"


def _update_disk_registry(
    customer_dir: Path,
    *,
    repo_id: str,
    git_url: str,
    size_bytes: int,
    files_indexed: int,
    chunks: int,
    source: str = "public",
) -> None:
    registry_path = customer_dir / _REGISTRY_FILENAME
    registry: dict[str, dict[str, object]] = {}
    if registry_path.exists():
        try:
            registry = json.loads(registry_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            registry = {}
    registry[repo_id] = {
        "git_url": git_url,
        "size_bytes": size_bytes,
        "files_indexed": files_indexed,
        "chunks": chunks,
        "source": source,
    }
    registry_path.write_text(json.dumps(registry, indent=2), encoding="utf-8")


def restore_from_disk(workspace_root: str | Path) -> dict[str, dict[str, IngestedRepo]]:
    """Rebuild the in-memory store from on-disk registries and indexes."""
    root = Path(workspace_root)
    restored: dict[str, dict[str, IngestedRepo]] = {}
    if not root.is_dir():
        return restored
    for customer_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        registry_path = customer_dir / _REGISTRY_FILENAME
        if not registry_path.exists():
            continue
        try:
            registry = json.loads(registry_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log.warning("customer_repo_registry_unreadable", customer=customer_dir.name)
            continue
        for repo_id, meta in registry.items():
            index_path = customer_dir / f"{repo_id}.index.json"
            if not index_path.exists():
                continue
            try:
                index = RepoIndex.load(index_path)
            except ValueError:
                log.warning("customer_repo_index_unreadable", repo_id=repo_id)
                continue
            restored.setdefault(customer_dir.name, {})[repo_id] = IngestedRepo(
                repo_id=repo_id,
                git_url=str(meta.get("git_url", "")),
                root=customer_dir / repo_id,
                size_bytes=int(meta.get("size_bytes", 0)),
                index=index,
                source=str(meta.get("source", "public")),
            )
    if restored:
        log.info(
            "customer_repos_restored_from_disk",
            customers=len(restored),
            repos=sum(len(v) for v in restored.values()),
        )
    return restored


# --- lazy snapshot rebuild (hardening item 6) -------------------------------
#
# A snapshot counts as loaded only when its materialised tree is on
# disk: an index restored into memory from the DB payload whose clone
# directory was wiped with the ephemeral filesystem cannot serve the
# planner, the executor, a reindex or an architecture scan. On a miss
# the rebuild re-clones from the persisted source — never eager at
# boot (free-tier cold start), always on first touch.

_REBUILD_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_REBUILD_LOCKS_GUARD = threading.Lock()


def _rebuild_lock(customer_id: str, repo_id: str) -> threading.Lock:
    """The single-flight lock for one (customer, repo) rebuild."""
    key = (customer_id, repo_id)
    with _REBUILD_LOCKS_GUARD:
        lock = _REBUILD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _REBUILD_LOCKS[key] = lock
        return lock


def _registry_source(request: Request, customer_id: str, repo_id: str) -> tuple[str, str] | None:
    """(git_url, source) for a repo from the persistent registry, if any."""
    store = getattr(request.app.state, "usage_store", None)
    if store is not None:
        try:
            for record in store.load_repos():
                if record.customer_id == customer_id and record.repo_id == repo_id:
                    return record.git_url, record.source
        except Exception:  # noqa: BLE001 - registry is one of several sources
            log.warning("customer_repo_registry_lookup_failed", repo_id=repo_id)
    customer_dir = Path(settings.customer_workspace_root) / customer_id
    registry_path = customer_dir / _REGISTRY_FILENAME
    if registry_path.exists():
        try:
            registry = json.loads(registry_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            registry = {}
        meta = registry.get(repo_id)
        if isinstance(meta, dict) and meta.get("git_url"):
            return str(meta["git_url"]), str(meta.get("source", "public"))
    return None


def _save_registry_record(request: Request, repo: IngestedRepo, customer_id: str) -> None:
    """Persist a (re)built repo in the registry — best-effort, like ingest."""
    store = getattr(request.app.state, "usage_store", None)
    if store is None:
        return
    try:
        from apps.api.core import persistence

        store.save_repo(
            persistence.record_for_repo(
                customer_id, repo.repo_id, repo.git_url, repo.index, repo.size_bytes,
                source=repo.source,
            )
        )
    except Exception:  # noqa: BLE001 - a registry failure must not fail the request
        log.warning("customer_repo_registry_save_failed", repo_id=repo.repo_id)


def ensure_repo_loaded(
    request: Request,
    *,
    customer_id: str,
    repo_id: str,
    git_url: str | None = None,
    source: str | None = None,
    auth_env: dict[str, str] | None = None,
) -> tuple[IngestedRepo, bool] | None:
    """Return ``(repo, rebuilt)`` for a previously ingested repository.

    ``rebuilt`` is True when this call (or the single-flight holder it
    waited on) had to rebuild the snapshot. Returns None when no
    persisted source for the repo exists at all — the caller keeps its
    plain not-found behaviour for repos that were never ingested.
    Raises :class:`SnapshotUnavailable` when a persisted source exists
    but the rebuild fails (source unreachable / access lost).
    """
    store = get_customer_store(request)
    existing = store.get(customer_id, {}).get(repo_id)
    if existing is not None and existing.root.is_dir():
        return existing, False
    # Single-flight: one rebuild per repo; concurrent first touches
    # wait on the lock and then see the finished snapshot in the store.
    with _rebuild_lock(customer_id, repo_id):
        existing = store.get(customer_id, {}).get(repo_id)
        if existing is not None and existing.root.is_dir():
            return existing, True
        url = git_url
        src = source
        if not url:
            found = _registry_source(request, customer_id, repo_id)
            if found is not None:
                url, found_source = found
                src = src or found_source
        if not url:
            return None
        src = src or "public"
        log.info(
            "customer_repo_snapshot_rebuild",
            customer_id=customer_id,
            repo_id=repo_id,
            source=src,
        )
        try:
            repo = ingest_repo(
                git_url=url,
                customer_id=customer_id,
                workspace_root=settings.customer_workspace_root,
                max_repo_bytes=settings.ingest_max_repo_bytes,
                clone_timeout_seconds=settings.ingest_clone_timeout_seconds,
                auth_env=auth_env if src == "github" else None,
                source=src,
            )
        except IngestError as exc:
            raise SnapshotUnavailable(
                "Repository snapshot is unavailable: it could not be rebuilt "
                f"from its recorded source ({url}) — {exc.detail} "
                "The repository is still linked; re-ingest it or restore "
                "access to its source to recover the snapshot."
            ) from exc
        store.setdefault(customer_id, {})[repo_id] = repo
        _save_registry_record(request, repo, customer_id)
        return repo, True


__all__ = [
    "IngestError",
    "IngestedRepo",
    "SnapshotUnavailable",
    "clone_repo",
    "customer_id_for_request",
    "ensure_repo_loaded",
    "get_customer_store",
    "github_auth_env",
    "ingest_repo",
    "repo_id_for_url",
    "restore_from_disk",
    "validate_git_url",
    "validate_github_url",
]
