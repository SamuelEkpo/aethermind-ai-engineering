"""Build runner + agent build step: stack detection, sandboxed runs,
and the one-bounded-fix-round loop. Builds use tiny local projects —
Python via compileall (no network) and Node with zero dependencies.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from apps.api.core import agent, build_runner
from packages.code_intelligence import RepoIndex

GOOD_PY = "def add(a, b):\n    return a + b\n"
BAD_PY = "def add(a, b):\n    return a +\n"


# ---------------------------------------------------------------------------
# Detection + runner
# ---------------------------------------------------------------------------


def test_detect_stack() -> None:
    assert build_runner.detect_stack({"package.json": "{}"}) == "node"
    assert build_runner.detect_stack({"pyproject.toml": ""}) == "python"
    assert build_runner.detect_stack({"requirements.txt": ""}) == "python"
    assert build_runner.detect_stack({"go.mod": ""}) == "go"
    assert build_runner.detect_stack({"Cargo.toml": ""}) == "rust"
    assert build_runner.detect_stack({"README.md": "hi"}) is None


def test_run_build_not_detected() -> None:
    outcome = build_runner.run_build({"README.md": "just docs"})
    assert outcome.status == "not_detected"
    assert outcome.stack is None


def test_run_build_python_compileall_passes() -> None:
    outcome = build_runner.run_build({"app.py": GOOD_PY}, build_timeout_seconds=60)
    assert outcome.status == "passed", outcome.log_tail
    assert outcome.stack == "python"


def test_run_build_python_syntax_error_fails() -> None:
    outcome = build_runner.run_build({"app.py": BAD_PY}, build_timeout_seconds=60)
    assert outcome.status == "failed"
    assert "SyntaxError" in outcome.log_tail


def test_run_build_node_pass_and_fail() -> None:
    good = {
        "package.json": '{"scripts": {"build": "node -e \\"process.exit(0)\\""}}',
        "index.js": "console.log('hi');\n",
    }
    outcome = build_runner.run_build(good, build_timeout_seconds=60, install_timeout_seconds=120)
    assert outcome.status == "passed", outcome.log_tail
    assert outcome.stack == "node"

    bad = {
        "package.json": '{"scripts": {"build": "node -e \\"process.exit(3)\\""}}',
        "index.js": "console.log('hi');\n",
    }
    outcome = build_runner.run_build(bad, build_timeout_seconds=60, install_timeout_seconds=120)
    assert outcome.status == "failed"
    assert "npm run build" in outcome.commands


def test_run_build_timeout_is_failure_not_hang() -> None:
    files = {
        "package.json": '{"scripts": {"build": "node -e \\"setTimeout(()=>{}, 30000)\\""}}',
        "index.js": "x\n",
    }
    outcome = build_runner.run_build(files, build_timeout_seconds=2, install_timeout_seconds=120)
    assert outcome.status == "failed"
    assert "timed out" in outcome.log_tail


def test_build_env_carries_no_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AETHERMIND_API_KEY_HASHES", "should-not-leak")
    monkeypatch.setenv("PAYSTACK_SECRET_KEY", "should-not-leak")
    files = {
        "package.json": (
            '{"scripts": {"build": "node -e \\"'
            "if (process.env.PAYSTACK_SECRET_KEY || process.env.AETHERMIND_API_KEY_HASHES) "
            'process.exit(9)\\""}}'
        ),
        "index.js": "x\n",
    }
    outcome = build_runner.run_build(files, build_timeout_seconds=60, install_timeout_seconds=120)
    assert outcome.status == "passed", outcome.log_tail


# ---------------------------------------------------------------------------
# Agent loop + build step (scripted fake LLM, real build runner)
# ---------------------------------------------------------------------------

APP_PY = "def add(a, b):\n    return a + b\n"

BREAKING_DIFF = """--- a/app.py
+++ b/app.py
@@ -1,2 +1,2 @@
 def add(a, b):
-    return a + b
+    return a +
"""

FIX_DIFF = """--- a/app.py
+++ b/app.py
@@ -1,2 +1,2 @@
 def add(a, b):
-    return a +
+    return a + b
"""

PLAN_JSON = '[{"title": "Change the add implementation", "query": "add", "file": "app.py"}]'
REVIEW_OK = '{"summary": "Looks fine.", "issues": [], "corrected_patches": []}'


class BuildFakeLLM:
    def __init__(self) -> None:
        self.prompts: list[str] = []

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if "planning stage" in prompt:
            return PLAN_JSON
        if "implementation stage" in prompt:
            return f"Rewrites the return.\n\n```diff\n{BREAKING_DIFF}```"
        if "self-review stage" in prompt:
            return REVIEW_OK
        if "build-fix stage" in prompt:
            return f"Fixes the syntax.\n\n```diff\n{FIX_DIFF}```"
        raise AssertionError(prompt[:80])


def _index(tmp_path: Path) -> RepoIndex:
    (tmp_path / "app.py").write_text(APP_PY, encoding="utf-8")
    return RepoIndex.build(tmp_path)


def _real_build(files: dict[str, str]) -> build_runner.BuildOutcome:
    return build_runner.run_build(files, build_timeout_seconds=60, install_timeout_seconds=120)


def test_agent_build_failure_then_fix_round_passes(tmp_path: Path) -> None:
    llm = BuildFakeLLM()
    result = agent.run_agent(
        index=_index(tmp_path),
        task="change the add implementation",
        llm=llm,
        build_fn=_real_build,
    )
    assert result.build_fix_attempted is True
    assert result.build_status == "passed", result.build_log_tail
    assert result.build_stack == "python"
    assert len(result.patches) == 2  # original + fix patch
    assert any("rebuild passed" in note for note in result.notes)
    assert result.llm_calls == 4  # plan + act + review + fix


def test_agent_build_passes_first_try(tmp_path: Path) -> None:
    class GoodLLM(BuildFakeLLM):
        def __call__(self, prompt: str) -> str:
            if "implementation stage" in prompt:
                self.prompts.append(prompt)
                return (
                    "Adds a docstring.\n\n```diff\n"
                    "--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,3 @@\n"
                    ' def add(a, b):\n+    """Add two numbers."""\n     return a + b\n```'
                )
            return super().__call__(prompt)

    result = agent.run_agent(
        index=_index(tmp_path),
        task="document the add function",
        llm=GoodLLM(),
        build_fn=_real_build,
    )
    assert result.build_status == "passed", result.build_log_tail
    assert result.build_fix_attempted is False
    assert result.llm_calls == 3


def test_agent_without_build_fn_reports_not_run(tmp_path: Path) -> None:
    result = agent.run_agent(
        index=_index(tmp_path),
        task="change the add implementation",
        llm=BuildFakeLLM(),
    )
    assert result.build_status == "not_run"
    assert result.build_fix_attempted is False
