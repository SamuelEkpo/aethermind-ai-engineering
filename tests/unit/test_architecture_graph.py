"""Architecture Intelligence T2 — scan, graph build, incremental.

A scratch multi-module repository with a known import cycle
(pkg ↔ web, plus a file-level cycle through pkg/__init__) and a
package re-export is scanned with the real machinery: the cycle,
the confirmed/inferred edge classification and the external edge
are asserted exactly, then one file is modified and the re-scan
must re-parse only that file (snapshot state hash changes, carried
files keep their records).
"""

from __future__ import annotations

from pathlib import Path

from packages.code_intelligence.architecture import (
    PreviousFile,
    scan_repository,
)
from packages.code_intelligence.parsers import FileFacts

FILES = {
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


def _write_repo(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


def _previous(outcome) -> dict[str, PreviousFile]:  # type: ignore[no-untyped-def]
    previous: dict[str, PreviousFile] = {}
    for path, record in outcome.files.items():
        if record.parse_status == "unsupported":
            previous[path] = PreviousFile(content_hash=record.content_hash, facts=None)
        else:
            previous[path] = PreviousFile(
                content_hash=record.content_hash,
                facts=FileFacts(
                    language=record.language or "",
                    parse_status=record.parse_status,
                    symbols=record.symbols,
                    imports=record.imports,
                    has_main_guard=record.has_main_guard,
                ),
            )
    return previous


def test_scan_finds_cycle_and_classifies_edges(tmp_path: Path) -> None:
    _write_repo(tmp_path, FILES)
    outcome = scan_repository(tmp_path)
    edges = {(e.source_path, e.target_path): e for e in outcome.edges}

    # Cross-module dependency, confirmed both ways.
    assert edges[("pkg/core.py", "web/app.py")].confidence == "confirmed"
    assert edges[("web/app.py", "pkg/core.py")].confidence == "confirmed"
    # ``from pkg import util`` — util is a submodule re-exported by
    # the package __init__: inferred, not confirmed.
    assert edges[("pkg/core.py", "pkg/util.py")].confidence == "inferred"
    # The package __init__ import itself is confirmed.
    assert edges[("pkg/__init__.py", "pkg/core.py")].confidence == "confirmed"
    # External dependency recorded as an external edge.
    external = edges[("pkg/core.py", "external:os")]
    assert external.external is True

    summary = outcome.summary
    assert summary["languages"] == ["python", "toml"]
    assert summary["frameworks"] == ["fastapi", "pytest"]
    assert summary["entry_points"] == ["main.py"]
    cycles = summary["circular_dependencies"]
    module_cycles = [c for c in cycles if c["scope"] == "module"]
    assert module_cycles and set(module_cycles[0]["members"]) == {"pkg", "web"}
    file_cycles = [c for c in cycles if c["scope"] == "file"]
    assert file_cycles and "pkg/core.py" in file_cycles[0]["members"]
    assert summary["symbol_count"] == 3


def test_scan_incremental_reparse_only_changed(tmp_path: Path) -> None:
    _write_repo(tmp_path, FILES)
    first = scan_repository(tmp_path)
    assert first.files_reparsed == 5  # 5 python files; toml unsupported
    assert first.files_carried == 0

    second = scan_repository(tmp_path, previous=_previous(first))
    assert second.files_reparsed == 0
    assert second.files_carried == 6
    assert second.repo_state_hash == first.repo_state_hash
    assert {(e.source_path, e.target_path, e.confidence) for e in second.edges} == {
        (e.source_path, e.target_path, e.confidence) for e in first.edges
    }

    (tmp_path / "pkg" / "util.py").write_text(
        "from pkg.core import run\n\ndef help_me():\n    return run\n\n"
        "def extra():\n    return 1\n",
        encoding="utf-8",
    )
    third = scan_repository(tmp_path, previous=_previous(second))
    assert third.files_reparsed == 1
    assert third.files_carried == 5
    assert third.repo_state_hash != first.repo_state_hash
    util = third.files["pkg/util.py"]
    assert [s.name for s in util.symbols] == ["help_me", "extra"]
    # The untouched file's records are carried over identically.
    assert third.files["pkg/core.py"].symbols == first.files["pkg/core.py"].symbols


def test_scan_degrades_broken_and_secret_files(tmp_path: Path) -> None:
    files = dict(FILES)
    files["pkg/broken.py"] = "def broken(:\n  $$$ not python\n"
    files["pkg/secret.py"] = 'API_KEY = "' + "sk" + '-live-1234567890abcdef"\n'
    _write_repo(tmp_path, files)
    outcome = scan_repository(tmp_path)
    assert outcome.files["pkg/broken.py"].parse_status == "failed"
    # Secret-bearing files are invisible to the graph, as to the index.
    assert "pkg/secret.py" not in outcome.files
    assert outcome.skipped.get("secret") == 1
    # The rest of the graph is unaffected.
    assert outcome.summary["symbol_count"] == 3
