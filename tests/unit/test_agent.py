"""Tests for the AetherMind coding agent (core loop + /v1/agent/run).

No network and no real model: the LLM is a scripted fake, both at the
core level (a plain callable) and at the API level (a fake external
backend on app.state, following the generate-routing test pattern).
Repo ingestion reuses the faked-clone pattern from
test_customer_repos.py.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from apps.api.core import agent, customer_repos, quota
from apps.api.core.config import settings
from apps.api.core.security import hash_api_key, key_id_for_hash
from apps.api.main import create_app
from fastapi.testclient import TestClient
from packages.code_intelligence import RepoIndex
from packages.model_router import BackendError

KEY_A = "am_acme_test-key-a"
KEY_B = "am_globex_test-key-b"
HASHES = f"{hash_api_key(KEY_A)},{hash_api_key(KEY_B)}"
PUBLIC = ["93.184.216.34"]

APP_PY = 'def signup(name):\n    return {"name": name}\n'

VALID_DIFF = """--- a/app.py
+++ b/app.py
@@ -1,2 +1,4 @@
 def signup(name):
+    if not name:
+        raise ValueError("name required")
     return {"name": name}
"""

CORRECTED_DIFF = """--- a/app.py
+++ b/app.py
@@ -1,2 +1,4 @@
 def signup(name):
+    if name is None:
+        raise TypeError("name required")
     return {"name": name}
"""

PLAN_JSON = (
    '[{"title": "Add input validation to signup", "query": "signup name", "file": "app.py"}]'
)
REVIEW_OK = (
    '{"summary": "The patch is correct and minimal.", "issues": [], "corrected_patches": []}'
)


def _public_resolver(_host: str) -> list[str]:
    return PUBLIC


def _index(tmp_path: Path) -> RepoIndex:
    (tmp_path / "app.py").write_text(APP_PY, encoding="utf-8")
    return RepoIndex.build(tmp_path)


# ---------------------------------------------------------------------------
# Diff parsing / application
# ---------------------------------------------------------------------------


def test_parse_and_apply_valid_diff(tmp_path: Path) -> None:
    contents = agent.file_contents_from_index(_index(tmp_path))
    parsed = agent.parse_unified_diff(VALID_DIFF)
    assert parsed is not None
    assert parsed.file == "app.py"
    applied = agent.apply_diff(contents["app.py"], parsed)
    assert applied is not None
    assert 'raise ValueError("name required")' in applied
    assert applied.startswith("def signup(name):\n    if not name:")


def test_apply_diff_rejects_context_mismatch(tmp_path: Path) -> None:
    parsed = agent.parse_unified_diff(VALID_DIFF)
    assert parsed is not None
    assert agent.apply_diff("def other():\n    pass\n", parsed) is None


def test_parse_diff_rejects_bad_hunk_counts() -> None:
    bad = VALID_DIFF.replace("@@ -1,2 +1,4 @@", "@@ -1,3 +1,4 @@")
    assert agent.parse_unified_diff(bad) is None


def test_parse_diff_rejects_deletion() -> None:
    deletion = VALID_DIFF.replace("+++ b/app.py", "+++ /dev/null")
    assert agent.parse_unified_diff(deletion) is None


def test_extract_diff_fenced_and_unfenced() -> None:
    fenced, explanation = agent.extract_diff(f"Adds a guard.\n\n```diff\n{VALID_DIFF}```\n")
    assert fenced is not None and fenced.startswith("--- a/app.py")
    assert explanation == "Adds a guard."
    plain, _ = agent.extract_diff(f"Adds a guard.\n\n{VALID_DIFF}")
    assert plain is not None and plain.startswith("--- a/app.py")
    none, prose = agent.extract_diff("No change needed here.")
    assert none is None and prose == "No change needed here."


def test_parse_plan_variants() -> None:
    steps = agent.parse_plan(PLAN_JSON, max_steps=5)
    assert len(steps) == 1
    assert steps[0].file == "app.py"
    strings = agent.parse_plan('["first step", "second step"]', max_steps=5)
    assert [s.title for s in strings] == ["first step", "second step"]
    capped = agent.parse_plan('["a", "b", "c"]', max_steps=2)
    assert len(capped) == 2
    assert agent.parse_plan("not json at all", max_steps=5) == []
    assert agent.parse_plan('{"not": "a list"}', max_steps=5) == []


# ---------------------------------------------------------------------------
# Core loop with a scripted fake LLM
# ---------------------------------------------------------------------------


class FakeLLM:
    """Prompt-marker dispatch: plan / act / review phases."""

    def __init__(
        self,
        *,
        plan: str = PLAN_JSON,
        act: str | None = None,
        review: str = REVIEW_OK,
    ) -> None:
        self.plan = plan
        self.act = act if act is not None else f"Adds a guard clause.\n\n```diff\n{VALID_DIFF}```"
        self.review = review
        self.prompts: list[str] = []

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if "planning stage" in prompt:
            return self.plan
        if "implementation stage" in prompt:
            return self.act
        if "self-review stage" in prompt:
            return self.review
        raise AssertionError(f"unexpected prompt: {prompt[:80]}")


def test_run_agent_end_to_end(tmp_path: Path) -> None:
    llm = FakeLLM()
    charged: list[int] = []
    result = agent.run_agent(
        index=_index(tmp_path),
        task="add input validation to the signup handler",
        llm=llm,
        on_llm_call=lambda: charged.append(1),
    )
    assert [s.title for s in result.plan] == ["Add input validation to signup"]
    assert len(result.patches) == 1
    assert result.patches[0].file == "app.py"
    assert "ValueError" in result.patches[0].diff
    assert result.patches[0].explanation == "Adds a guard clause."
    assert "correct and minimal" in result.review_notes
    assert result.llm_calls == 3  # plan + act + review
    assert len(charged) == 3  # quota callback fired once per successful call
    assert result.searches == 1
    assert result.steps_completed == 1


def test_run_agent_malformed_plan_falls_back(tmp_path: Path) -> None:
    llm = FakeLLM(plan="Sorry, I cannot format that as JSON.")
    result = agent.run_agent(index=_index(tmp_path), task="validate signup input", llm=llm)
    assert len(result.plan) == 1
    assert result.plan[0].title == "validate signup input"
    assert any("could not be parsed" in note for note in result.notes)
    assert len(result.patches) == 1  # the run still produced work


def test_run_agent_malformed_act_output_no_crash(tmp_path: Path) -> None:
    llm = FakeLLM(act="I thought about it and decided everything is fine.")
    result = agent.run_agent(index=_index(tmp_path), task="validate signup input", llm=llm)
    assert result.patches == []
    assert any("proposed no patch" in note for note in result.notes)
    assert "nothing to review" in result.review_notes
    assert result.llm_calls == 2  # review call is skipped when there are no patches


def test_run_agent_invalid_diff_discarded(tmp_path: Path) -> None:
    bad_act = (
        "Change it.\n\n```diff\n"
        + VALID_DIFF.replace('return {"name": name}', 'return {"nombre": name}')
        + "```"
    )
    llm = FakeLLM(act=bad_act)
    result = agent.run_agent(index=_index(tmp_path), task="validate signup input", llm=llm)
    assert result.patches == []
    assert any("did not apply cleanly" in note for note in result.notes)


def test_run_agent_call_cap_enforced(tmp_path: Path) -> None:
    plan = (
        '[{"title": "s1", "query": "signup", "file": "app.py"},'
        ' {"title": "s2", "query": "signup", "file": "app.py"},'
        ' {"title": "s3", "query": "signup", "file": "app.py"}]'
    )
    llm = FakeLLM(plan=plan)
    result = agent.run_agent(
        index=_index(tmp_path), task="validate signup input", llm=llm, max_llm_calls=2
    )
    assert result.llm_calls == 2
    assert result.steps_completed == 1
    assert any("budget" in note for note in result.notes)


def test_run_agent_review_correction_replaces_patch(tmp_path: Path) -> None:
    import json as _json

    review = _json.dumps(
        {
            "summary": "The guard should reject None explicitly.",
            "issues": ["empty-string check misses None"],
            "corrected_patches": [{"file": "app.py", "diff": CORRECTED_DIFF}],
        }
    )
    llm = FakeLLM(review=review)
    result = agent.run_agent(index=_index(tmp_path), task="validate signup input", llm=llm)
    assert len(result.patches) == 1
    assert "TypeError" in result.patches[0].diff
    assert "Issues flagged" in result.review_notes
    assert any("corrected" in note for note in result.notes)


def test_run_agent_invalid_correction_keeps_original(tmp_path: Path) -> None:
    import json as _json

    broken = CORRECTED_DIFF.replace('return {"name": name}', 'return {"x": 1}')
    review = _json.dumps(
        {
            "summary": "Needs a fix.",
            "issues": ["something"],
            "corrected_patches": [{"file": "app.py", "diff": broken}],
        }
    )
    llm = FakeLLM(review=review)
    result = agent.run_agent(index=_index(tmp_path), task="validate signup input", llm=llm)
    assert len(result.patches) == 1
    assert "ValueError" in result.patches[0].diff  # original kept
    assert any("did not validate" in note for note in result.notes)


def test_run_agent_plan_provider_failure_raises(tmp_path: Path) -> None:
    def failing_llm(_prompt: str) -> str:
        raise agent.AgentLLMError("provider down")

    with pytest.raises(agent.AgentProviderError):
        agent.run_agent(index=_index(tmp_path), task="anything at all", llm=failing_llm)


# ---------------------------------------------------------------------------
# API level: fake external backend + faked clone (customer-repos pattern)
# ---------------------------------------------------------------------------


class FakeBackend:
    """Stands in for the OpenAI-compatible external backend."""

    def __init__(self, *, fail: bool = False, review: str = REVIEW_OK) -> None:
        self.fail = fail
        self.review = review
        self.calls = 0

    def generate(self, prompt: str, **_: Any) -> dict[str, Any]:
        self.calls += 1
        if self.fail:
            raise BackendError("fake provider failure")
        if "planning stage" in prompt:
            completion = PLAN_JSON
        elif "implementation stage" in prompt:
            completion = f"Adds a guard clause.\n\n```diff\n{VALID_DIFF}```"
        elif "self-review stage" in prompt:
            completion = self.review
        else:  # pragma: no cover - defensive
            completion = ""
        return {
            "prompt": prompt,
            "text": prompt + completion,
            "completion": completion,
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "total_tokens": 15,
        }

    def info(self) -> dict[str, Any]:
        return {"model": "fake-model", "kind": "openai-compatible"}


def _fake_clone(url: str, dest: Path, _timeout: int) -> None:
    dest.mkdir(parents=True)
    (dest / "app.py").write_text(APP_PY, encoding="utf-8")


@pytest.fixture()
def api_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setattr(settings, "api_key_hashes", HASHES)
    monkeypatch.setattr(settings, "customer_workspace_root", str(tmp_path / "ws"))
    monkeypatch.setattr(customer_repos, "clone_repo", _fake_clone)
    monkeypatch.setattr(customer_repos, "_default_resolver", _public_resolver)
    return TestClient(create_app())


def _ingest(client: TestClient, key: str) -> str:
    response = client.post(
        "/v1/repos/ingest",
        json={"git_url": "https://github.com/acme/alpha.git"},
        headers={"X-API-Key": key},
    )
    assert response.status_code == 200, response.text
    return str(response.json()["repo_id"])


def test_agent_run_requires_api_key(api_client: TestClient) -> None:
    response = api_client.post("/v1/agent/run", json={"repo_id": "x", "task": "do a thing"})
    assert response.status_code == 401


def test_agent_run_unknown_repo_404(api_client: TestClient) -> None:
    api_client.app.state.external_backend = FakeBackend()
    response = api_client.post(
        "/v1/agent/run",
        json={"repo_id": "nope", "task": "do a thing"},
        headers={"X-API-Key": KEY_A},
    )
    assert response.status_code == 404


def test_agent_run_isolated_per_customer(api_client: TestClient) -> None:
    repo_id = _ingest(api_client, KEY_A)
    api_client.app.state.external_backend = FakeBackend()
    foreign = api_client.post(
        "/v1/agent/run",
        json={"repo_id": repo_id, "task": "validate signup input"},
        headers={"X-API-Key": KEY_B},
    )
    assert foreign.status_code == 404  # B cannot even see A's repo


def test_agent_run_without_provider_503(api_client: TestClient) -> None:
    repo_id = _ingest(api_client, KEY_A)
    api_client.app.state.external_backend = None
    response = api_client.post(
        "/v1/agent/run",
        json={"repo_id": repo_id, "task": "validate signup input"},
        headers={"X-API-Key": KEY_A},
    )
    assert response.status_code == 503


def test_agent_run_success_and_quota_accounting(api_client: TestClient) -> None:
    repo_id = _ingest(api_client, KEY_A)
    backend = FakeBackend()
    api_client.app.state.external_backend = backend
    response = api_client.post(
        "/v1/agent/run",
        json={
            "repo_id": repo_id,
            "task": "add input validation to the signup handler",
            "build": False,
        },
        headers={"X-API-Key": KEY_A},
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["build"]["status"] == "not_run"
    assert data["plan"][0]["title"] == "Add input validation to signup"
    assert len(data["patches"]) == 1
    assert data["patches"][0]["file"] == "app.py"
    parsed = agent.parse_unified_diff(data["patches"][0]["diff"])
    assert parsed is not None  # returned patches are valid unified diffs
    assert data["usage"]["llm_calls"] == 3
    assert data["usage"]["generations_charged"] == 3
    assert backend.calls == 3

    usage = api_client.get("/v1/usage", headers={"X-API-Key": KEY_A})
    assert usage.status_code == 200
    # Each agent LLM call was charged 1:1 as a generation; the agent's
    # internal retrievals were NOT billed as searches.
    assert usage.json()["generations"]["used"] == 3
    assert usage.json()["searches"]["used"] == 0


def test_agent_run_provider_failure_502(api_client: TestClient) -> None:
    repo_id = _ingest(api_client, KEY_A)
    api_client.app.state.external_backend = FakeBackend(fail=True)
    response = api_client.post(
        "/v1/agent/run",
        json={"repo_id": repo_id, "task": "validate signup input"},
        headers={"X-API-Key": KEY_A},
    )
    assert response.status_code == 502
    assert "secret" not in response.text


def test_agent_run_quota_exceeded_429(api_client: TestClient) -> None:
    repo_id = _ingest(api_client, KEY_A)
    api_client.app.state.external_backend = FakeBackend()
    headers = {"X-API-Key": KEY_A}
    # Prime the persistent store, then exhaust the trial generation
    # allowance (25/month) for KEY_A's identity.
    api_client.get("/v1/usage", headers=headers)
    store = api_client.app.state.usage_store
    customer_id = key_id_for_hash(hash_api_key(KEY_A))
    for _ in range(25):
        store.increment_usage(customer_id, quota.current_period(), "generation")
    response = api_client.post(
        "/v1/agent/run",
        json={"repo_id": repo_id, "task": "validate signup input"},
        headers=headers,
    )
    assert response.status_code == 429
    assert response.json()["detail"]["error"] == "monthly_quota_exceeded"


def test_agent_run_with_build_step(api_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from apps.api.core import build_runner

    seen: dict[str, dict[str, str]] = {}

    def fake_build(files: dict[str, str], **_: object) -> build_runner.BuildOutcome:
        seen["files"] = files
        return build_runner.BuildOutcome(
            status="passed", stack="python", log_tail="ok", commands=["compileall"]
        )

    monkeypatch.setattr(build_runner, "run_build", fake_build)
    repo_id = _ingest(api_client, KEY_A)
    api_client.app.state.external_backend = FakeBackend()
    response = api_client.post(
        "/v1/agent/run",
        json={"repo_id": repo_id, "task": "add input validation to the signup handler"},
        headers={"X-API-Key": KEY_A},
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["build"]["status"] == "passed"
    assert data["build"]["stack"] == "python"
    assert data["build"]["fix_attempted"] is False
    # The build received the PATCHED file set, not the original.
    assert 'raise ValueError("name required")' in seen["files"]["app.py"]


def test_agent_run_max_steps_validation(api_client: TestClient) -> None:
    repo_id = _ingest(api_client, KEY_A)
    api_client.app.state.external_backend = FakeBackend()
    response = api_client.post(
        "/v1/agent/run",
        json={"repo_id": repo_id, "task": "validate signup input", "max_steps": 11},
        headers={"X-API-Key": KEY_A},
    )
    assert response.status_code == 422
