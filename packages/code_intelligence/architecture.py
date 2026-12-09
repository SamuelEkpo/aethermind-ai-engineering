"""Architecture Intelligence: repository scan → dependency graph
(Rev 2.0 Capability 1, T1/T2).

:func:`scan_repository` walks an ingested repository snapshot with
exactly the eligibility rules of :class:`RepoIndex` (same extensions,
skip-dirs, size cap, symlink and secret exclusions — a secret-bearing
file is invisible to the graph just as it is to the index), parses
each supported file with :mod:`packages.code_intelligence.parsers`,
resolves its imports against the repository's own file set, and
produces:

- per-file records (content hash, parse status, symbols, imports);
- dependency edges between files — each marked **confirmed** (the
  import statement resolves to a file in the repository, or verbatim
  names an external module) or **inferred** (resolution required an
  assumption: a package ``__init__`` re-export, a TS path alias);
- a summary: languages, frameworks, entry points, module rollup
  with fan-in/fan-out coupling, circular dependencies (Tarjan SCC
  over the file and module graphs) and external dependencies.

Incremental by construction: given the previous scan's per-file
facts keyed by content hash, unchanged files are carried over
without re-parsing; only new/changed files are parsed. The snapshot
version + ``repo_state_hash`` make the increment provable.

Everything here is pure analysis of untrusted content: parsing
extracts facts, never executes code, and import text is treated as
data. The persistence layer lives in
:mod:`packages.agent_engine.architecture_service`.
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from packages.data_pipeline.filters import SKIP_DIRS, load_text
from packages.data_pipeline.secret_scan import scan_secrets

from .index import DEFAULT_EXTENSIONS
from .parsers import FileFacts, ImportFact, SymbolFact, language_for_path, parse_source

# Display languages by extension — mirrors the planner's map (kept
# local so code_intelligence does not import the agent engine).
_LANGUAGE_BY_EXT = {
    ".py": "python",
    ".js": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".jsx": "javascript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".rb": "ruby",
    ".php": "php",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".md": "markdown",
    ".json": "json",
    ".yml": "yaml",
    ".yaml": "yaml",
    ".toml": "toml",
    ".html": "html",
    ".css": "css",
}

_KNOWN_FRAMEWORKS = (
    "fastapi", "django", "flask", "pytest", "sqlalchemy", "alembic",
    "celery", "react", "next", "vue", "angular", "svelte", "express",
    "nestjs", "tailwindcss", "vite", "jest", "vitest",
)

_PY_ENTRY_BASENAMES = {"__main__.py", "main.py", "manage.py", "wsgi.py", "asgi.py"}
_JS_ENTRY_BASENAMES = {"main.ts", "main.js", "server.ts", "server.js", "app.ts", "app.js"}
_MAX_FILE_BYTES = 256 * 1024


@dataclass(frozen=True)
class FileRecord:
    path: str
    language: str | None  # display language (any indexed file)
    content_hash: str
    size_bytes: int
    parse_status: str  # ok | failed | unsupported
    carried: bool = False
    symbols: tuple[SymbolFact, ...] = ()
    imports: tuple[ImportFact, ...] = ()
    has_main_guard: bool = False


@dataclass(frozen=True)
class EdgeFact:
    source_path: str
    target_path: str
    kind: str = "imports"
    confidence: str = "confirmed"  # confirmed | inferred
    external: bool = False


@dataclass
class ScanOutcome:
    files: dict[str, FileRecord]
    edges: list[EdgeFact]
    summary: dict[str, Any]
    repo_state_hash: str
    files_reparsed: int
    files_carried: int
    skipped: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class PreviousFile:
    """The previous snapshot's facts for one file, for carry-over."""

    content_hash: str
    facts: FileFacts | None  # None = unsupported language


# ---------------------------------------------------------------------------
# File collection (RepoIndex eligibility rules)
# ---------------------------------------------------------------------------


def _is_skipped_dir(name: str, skip_dirs: frozenset[str]) -> bool:
    return name in skip_dirs or name.endswith(".egg-info")


def collect_files(root: str | Path) -> tuple[dict[str, tuple[str, str]], dict[str, int]]:
    """Walk ``root`` → {repo-relative path: (text, sha256)} + skip counts.

    Mirrors RepoIndex.build: extension allowlist, no symlinks, size
    cap, undecodable/binary rejection, secret-bearing files excluded.
    """
    root_path = Path(root)
    if not root_path.is_dir():
        raise NotADirectoryError(f"not a directory: {root_path}")
    wanted = {e.lower() for e in DEFAULT_EXTENSIONS}
    files: dict[str, tuple[str, str]] = {}
    skipped: dict[str, int] = {}

    def skip(reason: str) -> None:
        skipped[reason] = skipped.get(reason, 0) + 1

    for dirpath, dirnames, filenames in os.walk(root_path, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if not _is_skipped_dir(d, SKIP_DIRS))
        for filename in sorted(filenames):
            path = Path(dirpath) / filename
            if path.suffix.lower() not in wanted:
                continue
            if path.is_symlink():
                skip("symlink")
                continue
            try:
                if path.stat().st_size > _MAX_FILE_BYTES:
                    skip("too-large")
                    continue
                data = path.read_bytes()
            except OSError:
                skip("unreadable")
                continue
            text, reason = load_text(data, _MAX_FILE_BYTES)
            if text is None:
                skip(reason or "rejected")
                continue
            if scan_secrets(text):
                skip("secret")
                continue
            rel = path.relative_to(root_path).as_posix()
            files[rel] = (text, hashlib.sha256(data).hexdigest())
    return files, skipped


# ---------------------------------------------------------------------------
# Import resolution → edges
# ---------------------------------------------------------------------------


def _py_candidates(parts: list[str], files: set[str]) -> str | None:
    base = "/".join(parts)
    for candidate in (f"{base}.py", f"{base}/__init__.py"):
        if candidate in files:
            return candidate
    return None


def _py_resolve_prefix(parts: list[str], files: set[str]) -> str | None:
    """Longest importable prefix of a dotted path that is a real file."""
    for end in range(len(parts), 0, -1):
        found = _py_candidates(parts[:end], files)
        if found is not None:
            return found
    return None


def _external_target(module: str) -> str:
    parts = [p for p in module.split("/") if p]
    dotted = [p for p in module.split(".") if p]
    segs = parts if parts else dotted
    if not segs:
        return "external:"
    if segs[0].startswith("@") and len(segs) > 1:
        return f"external:{segs[0]}/{segs[1]}"
    return f"external:{segs[0]}"


def _python_edges(
    importer: str, imp: ImportFact, files: set[str], out: set[EdgeFact]
) -> None:
    def add(target: str, confidence: str, external: bool = False) -> None:
        if target != importer:
            out.add(
                EdgeFact(
                    source_path=importer,
                    target_path=target,
                    confidence=confidence,
                    external=external,
                )
            )

    if imp.level > 0:
        package = importer.split("/")[:-1]  # directory parts of the importer
        ascend = imp.level - 1
        if ascend > len(package):
            return
        base = package[: len(package) - ascend] if ascend else list(package)
        parts = base + ([p for p in imp.module.split(".") if p] if imp.module else [])
        if not imp.module:
            # ``from . import x`` — the package itself + submodule names.
            init = "/".join([*base, "__init__.py"]) if base else "__init__.py"
            if init in files:
                add(init, "confirmed")
                for name in imp.names:
                    for candidate in (
                        "/".join([*base, f"{name}.py"]),
                        "/".join([*base, name, "__init__.py"]),
                    ):
                        if candidate in files:
                            add(candidate, "inferred")
            return
    else:
        parts = [p for p in imp.module.split(".") if p]

    if not parts:
        return
    resolved = _py_resolve_prefix(parts, files)
    if resolved is None:
        add(_external_target(imp.module), "confirmed", external=True)
        return
    add(resolved, "confirmed")
    if resolved.endswith("__init__.py") and imp.names:
        # ``from pkg import name`` where name is a submodule file: the
        # dependency is real only if pkg re-exports it — inferred.
        pkg_dir = resolved.rsplit("/", 1)[0] if "/" in resolved else ""
        for name in imp.names:
            for candidate in (
                f"{pkg_dir}/{name}.py" if pkg_dir else f"{name}.py",
                f"{pkg_dir}/{name}/__init__.py" if pkg_dir else f"{name}/__init__.py",
            ):
                if candidate in files:
                    add(candidate, "inferred")


_JS_EXTS = (".ts", ".tsx", ".js", ".jsx", ".mjs")


def _js_resolve(spec: str, importer: str, files: set[str]) -> str | None:
    if spec.startswith(("@/", "~/")):
        base = spec[2:]
    elif spec.startswith("."):
        base_dir = posixpath.dirname(importer)
        base = posixpath.normpath(posixpath.join(base_dir, spec))
    else:
        return None
    candidates = [base]
    candidates += [base + ext for ext in _JS_EXTS]
    candidates += [f"{base}/index{ext}" for ext in _JS_EXTS]
    for candidate in candidates:
        if candidate in files:
            return candidate
    return None


def _js_edges(importer: str, imp: ImportFact, files: set[str], out: set[EdgeFact]) -> None:
    spec = imp.module
    if not spec:
        return
    if spec.startswith("."):
        resolved = _js_resolve(spec, importer, files)
        if resolved is not None and resolved != importer:
            out.add(EdgeFact(source_path=importer, target_path=resolved, confidence="confirmed"))
        return
    if spec.startswith(("@/", "~/")):
        resolved = _js_resolve(spec, importer, files)
        if resolved is not None and resolved != importer:
            out.add(EdgeFact(source_path=importer, target_path=resolved, confidence="inferred"))
            return
    out.add(
        EdgeFact(
            source_path=importer,
            target_path=_external_target(spec),
            confidence="confirmed",
            external=True,
        )
    )


def build_edges(files: dict[str, FileRecord]) -> list[EdgeFact]:
    """Resolve every file's imports against the repository file set."""
    paths = set(files)
    raw: set[EdgeFact] = set()
    for record in files.values():
        parse_language = language_for_path(record.path)
        for imp in record.imports:
            if parse_language == "python":
                _python_edges(record.path, imp, paths, raw)
            elif parse_language in ("javascript", "typescript", "tsx"):
                _js_edges(record.path, imp, paths, raw)
    # A confirmed edge supersedes an inferred one for the same pair.
    confirmed = {(e.source_path, e.target_path) for e in raw if e.confidence == "confirmed"}
    edges = [
        e
        for e in raw
        if e.confidence == "confirmed" or (e.source_path, e.target_path) not in confirmed
    ]
    return sorted(edges, key=lambda e: (e.source_path, e.target_path, e.confidence))


# ---------------------------------------------------------------------------
# Graph analysis: modules, coupling, cycles
# ---------------------------------------------------------------------------


def module_of(path: str) -> str:
    directory = posixpath.dirname(path)
    return directory.replace("/", ".") if directory else "(root)"


def _tarjan_scc(nodes: list[str], adjacency: dict[str, set[str]]) -> list[list[str]]:
    """Strongly connected components (iterative Tarjan)."""
    index_counter = [0]
    stack: list[str] = []
    lowlink: dict[str, int] = {}
    index: dict[str, int] = {}
    on_stack: set[str] = set()
    result: list[list[str]] = []

    for root in nodes:
        if root in index:
            continue
        work: list[tuple[str, int]] = [(root, 0)]
        while work:
            node, child_i = work[-1]
            if child_i == 0:
                index[node] = index_counter[0]
                lowlink[node] = index_counter[0]
                index_counter[0] += 1
                stack.append(node)
                on_stack.add(node)
            recurse = False
            neighbours = sorted(adjacency.get(node, ()))
            for i in range(child_i, len(neighbours)):
                nxt = neighbours[i]
                if nxt not in index:
                    work[-1] = (node, i + 1)
                    work.append((nxt, 0))
                    recurse = True
                    break
                if nxt in on_stack:
                    lowlink[node] = min(lowlink[node], index[nxt])
            if recurse:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                lowlink[parent] = min(lowlink[parent], lowlink[node])
            if lowlink[node] == index[node]:
                component: list[str] = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    component.append(member)
                    if member == node:
                        break
                result.append(sorted(component))
    return result


def analyse_graph(
    files: dict[str, FileRecord], edges: list[EdgeFact]
) -> dict[str, Any]:
    """Module rollup, fan-in/fan-out coupling and cycle findings."""
    internal = [e for e in edges if not e.external]
    modules: dict[str, dict[str, int]] = {}
    for record in files.values():
        entry = modules.setdefault(module_of(record.path), {"files": 0, "symbols": 0})
        entry["files"] += 1
        entry["symbols"] += len(record.symbols)
    fan_in: dict[str, int] = dict.fromkeys(modules, 0)
    fan_out: dict[str, int] = dict.fromkeys(modules, 0)
    module_pairs: set[tuple[str, str]] = set()
    for edge in internal:
        source_module = module_of(edge.source_path)
        target_module = module_of(edge.target_path)
        if source_module != target_module:
            module_pairs.add((source_module, target_module))
    for source_module, target_module in module_pairs:
        fan_out[source_module] = fan_out.get(source_module, 0) + 1
        fan_in[target_module] = fan_in.get(target_module, 0) + 1

    module_list: list[dict[str, Any]] = [
        {
            "name": name,
            "files": counts["files"],
            "symbols": counts["symbols"],
            "fan_in": fan_in.get(name, 0),
            "fan_out": fan_out.get(name, 0),
        }
        for name, counts in sorted(modules.items())
    ]
    coupled = [
        {**m, "total": m["fan_in"] + m["fan_out"]}
        for m in module_list
        if m["fan_in"] + m["fan_out"] >= 4
    ]
    coupled.sort(key=lambda m: (-int(m["total"]), str(m["name"])))

    file_adjacency: dict[str, set[str]] = {}
    for edge in internal:
        file_adjacency.setdefault(edge.source_path, set()).add(edge.target_path)
    file_cycles = [
        component
        for component in _tarjan_scc(sorted(files), file_adjacency)
        if len(component) > 1
    ]
    module_adjacency: dict[str, set[str]] = {}
    for source_module, target_module in module_pairs:
        module_adjacency.setdefault(source_module, set()).add(target_module)
    module_cycles = [
        component
        for component in _tarjan_scc(sorted(modules), module_adjacency)
        if len(component) > 1
    ]
    cycles: list[dict[str, Any]] = [
        {"scope": "file", "members": component} for component in file_cycles
    ] + [{"scope": "module", "members": component} for component in module_cycles]
    return {
        "modules": module_list,
        "tightly_coupled_modules": coupled[:10],
        "circular_dependencies": cycles,
    }


# ---------------------------------------------------------------------------
# Manifests: frameworks + JS entry points
# ---------------------------------------------------------------------------


def _manifest_dependencies(root: Path) -> dict[str, list[str]]:
    """Dependency names from root manifests (bounded, best-effort).

    Mirrors the Project DNA manifest reading; manifests carrying
    secret-shaped content are ignored, like everywhere else.
    """
    found: dict[str, list[str]] = {}

    def read(name: str) -> str | None:
        path = root / name
        try:
            if not path.is_file() or path.is_symlink() or path.stat().st_size > _MAX_FILE_BYTES:
                return None
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        return None if scan_secrets(text) else text

    def clean(name: str) -> str:
        return re.split(r"[<>=!~;\[\s]", name, maxsplit=1)[0].strip()

    requirements = read("requirements.txt")
    if requirements:
        names = []
        for line in requirements.splitlines():
            line = line.strip()
            if not line or line.startswith(("#", "-")):
                continue
            name = clean(line)
            if name:
                names.append(name)
        if names:
            found["python"] = sorted(set(names))
    pyproject = read("pyproject.toml")
    if pyproject:
        names = []
        in_deps = False
        for line in pyproject.splitlines():
            stripped = line.strip()
            if stripped.startswith("dependencies"):
                names.extend(clean(n) for n in re.findall(r'"([A-Za-z0-9_.\-]+)', stripped))
                in_deps = "]" not in stripped
                continue
            if in_deps:
                match = re.match(r'"([A-Za-z0-9_.\-]+)', stripped)
                if match:
                    names.append(clean(match.group(1)))
                if stripped.startswith("]"):
                    in_deps = False
        if names:
            found["python"] = sorted(set(found.get("python", [])) | set(names))
    package_json = read("package.json")
    if package_json:
        try:
            parsed = json.loads(package_json)
        except ValueError:
            parsed = {}
        names = []
        for key in ("dependencies", "devDependencies"):
            block = parsed.get(key) if isinstance(parsed, dict) else None
            if isinstance(block, dict):
                names.extend(str(name) for name in block)
        if names:
            found["node"] = sorted(set(names))
    return found


def _entry_points(files: dict[str, FileRecord], root: Path) -> list[str]:
    points: list[str] = []
    for path, record in files.items():
        basename = path.rsplit("/", 1)[-1]
        if record.has_main_guard or basename in _PY_ENTRY_BASENAMES or basename in _JS_ENTRY_BASENAMES or basename.startswith("index.") and (
            "/" not in path or path.startswith("src/")
        ):
            points.append(path)
    package_json = root / "package.json"
    try:
        if package_json.is_file() and package_json.stat().st_size <= _MAX_FILE_BYTES:
            parsed = json.loads(package_json.read_text(encoding="utf-8", errors="replace"))
            if isinstance(parsed, dict):
                main = parsed.get("main")
                if isinstance(main, str) and main in files and main not in points:
                    points.append(main)
    except (OSError, ValueError):
        pass
    return sorted(points)[:20]


# ---------------------------------------------------------------------------
# The scan
# ---------------------------------------------------------------------------


def repo_state_hash(root: str | Path) -> str:
    """The ``repo_state_hash`` a scan of ``root`` would produce.

    Computed from file contents alone (no parsing), so callers can
    check whether a rebuilt repository snapshot still matches the
    tree an existing architecture snapshot was taken from — the hash
    is exactly the one :func:`scan_repository` derives from its
    collected file records.
    """
    files, _skipped = collect_files(root)
    return hashlib.sha256(
        "\n".join(
            f"{path}:{digest}" for path, (_text, digest) in sorted(files.items())
        ).encode()
    ).hexdigest()


def scan_repository(
    root: str | Path,
    *,
    previous: dict[str, PreviousFile] | None = None,
) -> ScanOutcome:
    """Scan a repository snapshot into architecture facts.

    ``previous`` maps path → the prior scan's facts + content hash;
    files whose hash is unchanged are carried over unparsed.
    """
    root_path = Path(root)
    collected, skipped = collect_files(root_path)
    previous = previous or {}
    records: dict[str, FileRecord] = {}
    reparsed = 0
    carried = 0
    for path, (text, digest) in sorted(collected.items()):
        ext = "." + path.rsplit(".", 1)[-1].lower() if "." in path else ""
        display_language = _LANGUAGE_BY_EXT.get(ext)
        prior = previous.get(path)
        if prior is not None and prior.content_hash == digest and prior.facts is not None:
            facts = prior.facts
            records[path] = FileRecord(
                path=path,
                language=display_language or facts.language,
                content_hash=digest,
                size_bytes=len(text.encode("utf-8")),
                parse_status=facts.parse_status,
                carried=True,
                symbols=facts.symbols,
                imports=facts.imports,
                has_main_guard=facts.has_main_guard,
            )
            carried += 1
            continue
        if prior is not None and prior.content_hash == digest and prior.facts is None:
            records[path] = FileRecord(
                path=path,
                language=display_language,
                content_hash=digest,
                size_bytes=len(text.encode("utf-8")),
                parse_status="unsupported",
                carried=True,
            )
            carried += 1
            continue
        parsed = parse_source(path, text)
        if parsed is None:
            records[path] = FileRecord(
                path=path,
                language=display_language,
                content_hash=digest,
                size_bytes=len(text.encode("utf-8")),
                parse_status="unsupported",
            )
        else:
            records[path] = FileRecord(
                path=path,
                language=display_language or parsed.language,
                content_hash=digest,
                size_bytes=len(text.encode("utf-8")),
                parse_status=parsed.parse_status,
                symbols=parsed.symbols,
                imports=parsed.imports,
                has_main_guard=parsed.has_main_guard,
            )
            reparsed += 1

    edges = build_edges(records)
    graph = analyse_graph(records, edges)
    dependencies = _manifest_dependencies(root_path)
    declared = {name.lower() for names in dependencies.values() for name in names}
    frameworks = sorted(name for name in _KNOWN_FRAMEWORKS if name in declared)
    languages = sorted(
        {record.language for record in records.values() if record.language}
    )
    external = sorted({e.target_path for e in edges if e.external})
    state = hashlib.sha256(
        "\n".join(f"{path}:{rec.content_hash}" for path, rec in sorted(records.items())).encode()
    ).hexdigest()
    summary: dict[str, Any] = {
        "languages": languages,
        "frameworks": frameworks,
        "entry_points": _entry_points(records, root_path),
        "file_count": len(records),
        "parsed_files": sum(1 for r in records.values() if r.parse_status == "ok"),
        "failed_files": sum(1 for r in records.values() if r.parse_status == "failed"),
        "symbol_count": sum(len(r.symbols) for r in records.values()),
        "edge_count": len(edges),
        "confirmed_edges": sum(1 for e in edges if e.confidence == "confirmed"),
        "inferred_edges": sum(1 for e in edges if e.confidence == "inferred"),
        "external_dependencies": external,
        "modules": graph["modules"],
        "tightly_coupled_modules": graph["tightly_coupled_modules"],
        "circular_dependencies": graph["circular_dependencies"],
        "files_reparsed": reparsed,
        "files_carried": carried,
        "skipped": skipped,
    }
    return ScanOutcome(
        files=records,
        edges=edges,
        summary=summary,
        repo_state_hash=state,
        files_reparsed=reparsed,
        files_carried=carried,
        skipped=skipped,
    )


__all__ = [
    "EdgeFact",
    "FileRecord",
    "PreviousFile",
    "ScanOutcome",
    "analyse_graph",
    "build_edges",
    "collect_files",
    "module_of",
    "repo_state_hash",
    "scan_repository",
]
