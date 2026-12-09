"""Change Impact engine (Rev 2.0 Capability 5, T10) — pure tests.

The fixture is the Rev 2.0 worked example: modify the auth
middleware → the login, registration and protected routes plus the
auth tests must be identified, every hit carrying its evidence. A
file with no graph edges must report NO evidence — impact is never
invented.
"""

from __future__ import annotations

from typing import Any

from packages.agent_engine.impact import analyze_impact, is_test_file

MIDDLEWARE = "app/auth/middleware.py"

FILES = [
    MIDDLEWARE,
    "app/auth/passwords.py",
    "app/routes/login.py",
    "app/routes/registration.py",
    "app/routes/protected.py",
    "app/main.py",
    "app/util.py",  # isolated: no edges at all
    "app/a.py",
    "app/b.py",
    "tests/test_auth.py",
    "tests/test_passwords.py",
]


def _edge(source: str, target: str, confidence: str = "confirmed") -> dict[str, Any]:
    return {
        "source_path": source,
        "target_path": target,
        "kind": "imports",
        "confidence": confidence,
        "is_external": 0,
    }


EDGES = [
    _edge("app/routes/login.py", MIDDLEWARE),
    _edge("app/routes/registration.py", MIDDLEWARE),
    _edge("app/routes/protected.py", MIDDLEWARE),
    _edge("app/main.py", "app/routes/login.py"),
    _edge("app/main.py", "app/routes/protected.py"),
    _edge("tests/test_auth.py", MIDDLEWARE),
    _edge("app/a.py", "app/b.py"),
    _edge("app/b.py", "app/a.py"),
]

SYMBOLS = [
    {"file_path": MIDDLEWARE, "name": "require_auth",
     "qualified_name": "require_auth", "kind": "function"},
    {"file_path": "app/routes/login.py", "name": "login",
     "qualified_name": "login", "kind": "function"},
]

CYCLES = [{"scope": "file", "members": ["app/a.py", "app/b.py"]}]


def _analyze(**overrides: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "changed_files": [MIDDLEWARE],
        "changed_symbols": [],
        "edges": EDGES,
        "symbols": SYMBOLS,
        "all_files": FILES,
        "cycles": CYCLES,
        "snapshot_id": "snap-1",
        "snapshot_version": 3,
    }
    kwargs.update(overrides)
    return analyze_impact(**kwargs)


def test_worked_example_auth_middleware() -> None:
    report = _analyze()
    direct = {d["path"] for d in report["direct_dependents"]}
    assert direct == {
        "app/routes/login.py",
        "app/routes/registration.py",
        "app/routes/protected.py",
        "tests/test_auth.py",
    }
    indirect = {d["path"] for d in report["indirect_dependents"]}
    assert indirect == {"app/main.py"}

    # Every dependent carries the edge that implicates it.
    login = next(d for d in report["direct_dependents"] if d["path"] == "app/routes/login.py")
    assert login["evidence"][0]["changed_file"] == MIDDLEWARE
    assert login["evidence"][0]["edge"]["source"] == "app/routes/login.py"
    assert login["evidence"][0]["edge"]["target"] == MIDDLEWARE
    main = report["indirect_dependents"][0]
    assert main["evidence"][0]["via"] in {"app/routes/login.py", "app/routes/protected.py"}
    assert main["evidence"][0]["via_edge"]["target"] == MIDDLEWARE

    modules = {m["module"] for m in report["affected_modules"]}
    assert {"app.auth", "app.routes", "app", "tests"} <= modules

    tests = {t["path"]: t for t in report["affected_tests"]}
    assert "tests/test_auth.py" in tests
    assert tests["tests/test_auth.py"]["evidence_type"] == "dependency_edge"

    assert report["cycles"] == []
    assert report["files_without_graph_evidence"] == []
    assert report["risk"]["label"] == "heuristic, not a guarantee"
    assert "heuristic, not a guarantee" in report["disclaimer"]
    assert report["snapshot_id"] == "snap-1"
    assert report["snapshot_version"] == 3


def test_tests_found_by_naming_convention_without_edges() -> None:
    report = _analyze(changed_files=["app/auth/passwords.py"])
    tests = {t["path"]: t for t in report["affected_tests"]}
    assert "tests/test_passwords.py" in tests
    hit = tests["tests/test_passwords.py"]
    assert hit["evidence_type"] == "naming_convention"
    assert hit["evidence"][0]["changed_file"] == "app/auth/passwords.py"
    # No graph edges point at passwords.py — no dependents claimed.
    assert report["direct_dependents"] == []
    assert "app/auth/passwords.py" in report["files_without_graph_evidence"]


def test_no_edges_means_no_invented_impact() -> None:
    report = _analyze(changed_files=["app/util.py"])
    assert report["direct_dependents"] == []
    assert report["indirect_dependents"] == []
    assert report["affected_tests"] == []
    assert report["files_without_graph_evidence"] == ["app/util.py"]
    assert any("unknown, not zero" in f for f in report["risk"]["factors"])


def test_unknown_file_is_reported_not_analysed() -> None:
    report = _analyze(changed_files=["nope/missing.py"])
    assert report["unknown_files"] == ["nope/missing.py"]
    assert report["changed_files"] == []
    assert report["direct_dependents"] == []


def test_cycle_involvement_is_flagged_and_raises_risk() -> None:
    report = _analyze(changed_files=["app/a.py"])
    assert len(report["cycles"]) == 1
    hit = report["cycles"][0]
    assert hit["changed_files"] == ["app/a.py"]
    assert set(hit["cycle_members"]) == {"app/a.py", "app/b.py"}
    assert report["risk"]["level"] == "high"


def test_symbol_input_resolves_to_its_file() -> None:
    report = _analyze(changed_files=[], changed_symbols=["require_auth"])
    assert [c["path"] for c in report["changed_files"]] == [MIDDLEWARE]
    assert report["changed_files"][0]["via"] == "symbol"
    direct = {d["path"] for d in report["direct_dependents"]}
    assert "app/routes/login.py" in direct


def test_unresolved_symbol_is_reported() -> None:
    report = _analyze(changed_files=[], changed_symbols=["does_not_exist"])
    assert report["unresolved_symbols"] == ["does_not_exist"]
    assert report["changed_files"] == []


def test_is_test_file_conventions() -> None:
    assert is_test_file("tests/test_auth.py")
    assert is_test_file("app/auth_test.py")
    assert is_test_file("src/widget.test.ts")
    assert is_test_file("src/__tests__/widget.spec.ts")
    assert is_test_file("pkg/util_test.go")
    assert not is_test_file("app/auth/middleware.py")
    assert not is_test_file("src/contest.py")
    assert not is_test_file("src/latest.py")
