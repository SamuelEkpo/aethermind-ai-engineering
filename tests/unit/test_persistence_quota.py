"""Final stage: persistent repo registry, restart restore, monthly quotas.

Covers:
- the in-memory and database store backends (registry + usage counters);
- persistence across a simulated restart (new backend, same database);
- disk-registry restore in customer_repos;
- quota enforcement over HTTP: under-limit allowed, over-limit 429 with
  quota details, counters increment, per-key isolation, tier mapping.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from apps.api.core import customer_repos, persistence, quota
from apps.api.core.config import settings
from apps.api.core.security import hash_api_key, key_id_for_hash
from apps.api.main import create_app
from fastapi.testclient import TestClient
from packages.code_intelligence import RepoIndex

try:
    import aiosqlite  # noqa: F401

    _HAS_AIOSQLITE = True
except ImportError:
    _HAS_AIOSQLITE = False

# Captured at import time: the conftest autouse fixture replaces
# persistence.build_store with an in-memory stub during tests.
_REAL_BUILD_STORE = persistence.build_store

KEY_A = "am_acme_test-key-a"
KEY_B = "am_globex_test-key-b"
HASHES = f"{hash_api_key(KEY_A)},{hash_api_key(KEY_B)}"
KEY_A_ID = key_id_for_hash(hash_api_key(KEY_A))
PUBLIC = ["93.184.216.34"]


def _public_resolver(_host: str) -> list[str]:
    return PUBLIC


def _tiny_index(tmp_path: Path) -> RepoIndex:
    src = tmp_path / "src"
    src.mkdir(exist_ok=True)
    (src / "mod.py").write_text("def zebra_fn():\n    return 1\n", encoding="utf-8")
    return RepoIndex.build(src)


# --- store backends ---------------------------------------------------------


def test_inmemory_store_roundtrip() -> None:
    backend = persistence.InMemoryBackend()
    facade = persistence.StoreFacade(backend)
    assert facade.get_usage("cust", "2026-12") == {"searches": 0, "generations": 0}
    facade.increment_usage("cust", "2026-12", "search")
    facade.increment_usage("cust", "2026-12", "search")
    facade.increment_usage("cust", "2026-12", "generation")
    assert facade.get_usage("cust", "2026-12") == {"searches": 2, "generations": 1}
    # A different period starts clean.
    assert facade.get_usage("cust", "2027-01") == {"searches": 0, "generations": 0}


@pytest.mark.skipif(not _HAS_AIOSQLITE, reason="aiosqlite not installed")
def test_database_store_survives_restart(tmp_path: Path) -> None:
    url = f"sqlite+aiosqlite:///{tmp_path / 'store.db'}"
    index = _tiny_index(tmp_path)
    record = persistence.record_for_repo(
        "cust-1", "repo-1", "https://github.com/a/b.git", index, 42
    )

    first = persistence.DatabaseBackend(url)
    try:
        first.save_repo(record)
        first.increment_usage("cust-1", "2026-12", "search")
        first.increment_usage("cust-1", "2026-12", "generation")
    finally:
        first.close()

    # Simulated restart: a brand-new backend against the same database.
    second = persistence.DatabaseBackend(url)
    try:
        records = second.load_repos()
        assert len(records) == 1
        loaded = records[0]
        assert loaded.git_url == "https://github.com/a/b.git"
        assert loaded.size_bytes == 42
        assert loaded.index_json is not None
        rebuilt = RepoIndex.loads(loaded.index_json)
        assert rebuilt.search("zebra_fn"), "restored index must be searchable"
        assert second.get_usage("cust-1", "2026-12") == {"searches": 1, "generations": 1}
    finally:
        second.close()


def test_build_store_falls_back_when_database_unreachable() -> None:
    class _BadSettings:
        database_url = "postgresql+asyncpg://nobody:nope@127.0.0.1:1/nope"

    facade = _REAL_BUILD_STORE(_BadSettings())  # type: ignore[arg-type]
    try:
        assert facade.persistent is False
        assert isinstance(facade.backend, persistence.InMemoryBackend)
    finally:
        facade.close()


# --- disk restore -----------------------------------------------------------


def test_restore_from_disk_roundtrip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def _fake_clone(_url: str, dest: Path, _timeout: int) -> None:
        dest.mkdir(parents=True)
        (dest / "alpha.py").write_text("def alpha_zebra():\n    return 1\n", encoding="utf-8")

    repo = customer_repos.ingest_repo(
        git_url="https://github.com/acme/alpha.git",
        customer_id="cust-disk",
        workspace_root=tmp_path / "ws",
        max_repo_bytes=1024 * 1024,
        clone_timeout_seconds=10,
        clone_fn=_fake_clone,
        resolver=_public_resolver,
    )
    restored = customer_repos.restore_from_disk(tmp_path / "ws")
    assert restored["cust-disk"][repo.repo_id].git_url == "https://github.com/acme/alpha.git"
    assert restored["cust-disk"][repo.repo_id].index.search("alpha_zebra")


# --- quota over HTTP ----------------------------------------------------------

CONTENTS = {
    "https://github.com/acme/alpha.git": ("alpha.py", "def alpha_zebra():\n    return 1\n"),
}


def _fake_clone(url: str, dest: Path, _timeout: int) -> None:
    filename, text = CONTENTS[url]
    dest.mkdir(parents=True)
    (dest / filename).write_text(text, encoding="utf-8")


class FakeEngine:
    def generate(self, prompt: str, **_: Any) -> dict[str, Any]:
        return {
            "prompt": prompt,
            "text": prompt + " local",
            "completion": " local",
            "prompt_tokens": 1,
            "completion_tokens": 1,
            "total_tokens": 2,
        }

    def info(self) -> dict[str, Any]:
        return {"parameters": 1, "checkpoint": "x", "tokenizer": "y"}


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setattr(settings, "api_key_hashes", HASHES)
    monkeypatch.setattr(settings, "api_key_tiers", "")
    monkeypatch.setattr(settings, "customer_workspace_root", str(tmp_path / "ws"))
    monkeypatch.setattr(customer_repos, "clone_repo", _fake_clone)
    monkeypatch.setattr(customer_repos, "_default_resolver", _public_resolver)
    return TestClient(create_app())


def _set_trial_limits(monkeypatch: pytest.MonkeyPatch, *, searches: int, generations: int) -> None:
    monkeypatch.setitem(quota._TIER_LIMITS, "trial", (searches, generations))


def test_usage_endpoint_reports_tier_and_zeroes(client: TestClient) -> None:
    r = client.get("/v1/usage", headers={"X-API-Key": KEY_A})
    assert r.status_code == 200
    body = r.json()
    assert body["tier"] == "trial"
    assert body["searches"] == {"used": 0, "limit": 200}
    assert body["generations"] == {"used": 0, "limit": 25}
    assert body["quota_enforced"] is True


def test_search_quota_blocks_over_limit_and_counts(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_trial_limits(monkeypatch, searches=2, generations=25)
    headers = {"X-API-Key": KEY_A}
    client.post(
        "/v1/repos/ingest", json={"git_url": "https://github.com/acme/alpha.git"}, headers=headers
    )
    repo_id = client.get("/v1/repos", headers=headers).json()["repos"][0]["repo_id"]

    for _ in range(2):
        ok = client.get(
            "/v1/search", params={"q": "alpha_zebra", "repo_id": repo_id}, headers=headers
        )
        assert ok.status_code == 200

    usage = client.get("/v1/usage", headers=headers).json()
    assert usage["searches"]["used"] == 2

    blocked = client.get(
        "/v1/search", params={"q": "alpha_zebra", "repo_id": repo_id}, headers=headers
    )
    assert blocked.status_code == 429
    detail = blocked.json()["detail"]
    assert detail["error"] == "monthly_quota_exceeded"
    assert detail["kind"] == "searches"
    assert detail["tier"] == "trial"
    assert detail["used"] == 2
    assert detail["limit"] == 2
    assert detail["resets_on"].endswith("-01")

    # The blocked request did not consume more quota.
    assert client.get("/v1/usage", headers=headers).json()["searches"]["used"] == 2


def test_quota_is_per_key(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_trial_limits(monkeypatch, searches=1, generations=25)
    headers_a = {"X-API-Key": KEY_A}
    headers_b = {"X-API-Key": KEY_B}
    assert client.get("/v1/search", params={"q": "BM25"}, headers=headers_a).status_code == 200
    assert client.get("/v1/search", params={"q": "BM25"}, headers=headers_a).status_code == 429
    # Key B has its own counter and is unaffected.
    assert client.get("/v1/search", params={"q": "BM25"}, headers=headers_b).status_code == 200
    assert client.get("/v1/usage", headers=headers_b).json()["searches"]["used"] == 1


def test_tier_mapping_raises_limit(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_trial_limits(monkeypatch, searches=1, generations=25)
    monkeypatch.setattr(settings, "api_key_tiers", f"{KEY_A_ID}:pro")
    headers = {"X-API-Key": KEY_A}
    assert client.get("/v1/usage", headers=headers).json()["tier"] == "pro"
    # Pro limit (10,000) applies, not the trial limit of 1.
    for _ in range(3):
        assert client.get("/v1/search", params={"q": "BM25"}, headers=headers).status_code == 200


def test_generation_quota_blocks_over_limit(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_trial_limits(monkeypatch, searches=200, generations=1)
    client.app.state.engine = FakeEngine()
    headers = {"X-API-Key": KEY_A}
    body = {"prompt": "hello", "max_new_tokens": 8}
    assert client.post("/v1/generate", json=body, headers=headers).status_code == 200
    blocked = client.post("/v1/generate", json=body, headers=headers)
    assert blocked.status_code == 429
    assert blocked.json()["detail"]["kind"] == "generations"
    assert client.get("/v1/usage", headers=headers).json()["generations"]["used"] == 1


def test_failed_search_does_not_consume_quota(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_trial_limits(monkeypatch, searches=1, generations=25)
    headers = {"X-API-Key": KEY_A}
    missing = client.get(
        "/v1/search", params={"q": "x", "repo_id": "deadbeefdeadbeef"}, headers=headers
    )
    assert missing.status_code == 404
    assert client.get("/v1/usage", headers=headers).json()["searches"]["used"] == 0
