"""Customer repo ingestion MVP: URL validation, limits, per-key isolation.

No real git clone or network happens here: the clone function is faked
to write local files, and DNS resolution is faked to return a public IP
unless a test says otherwise.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from apps.api.core import customer_repos
from apps.api.core.config import settings
from apps.api.core.customer_repos import IngestError, validate_git_url
from apps.api.core.security import hash_api_key
from apps.api.main import create_app
from fastapi.testclient import TestClient

KEY_A = "am_acme_test-key-a"
KEY_B = "am_globex_test-key-b"
HASHES = f"{hash_api_key(KEY_A)},{hash_api_key(KEY_B)}"
PUBLIC = ["93.184.216.34"]


def _public_resolver(_host: str) -> list[str]:
    return PUBLIC


# --- URL validation -------------------------------------------------------


def test_validate_accepts_public_https_url() -> None:
    url = "https://github.com/example/project.git"
    assert validate_git_url(url, resolver=_public_resolver) == url


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/example/project.git",  # not https
        "git@github.com:example/project.git",  # ssh form, no https scheme
        "https://user:pass@github.com/example/project.git",  # credentials in URL
        "https://localhost/example/project.git",
        "https://api.internal/example/project.git",
        "https://service.local/example/project.git",
    ],
)
def test_validate_rejects_unsafe_urls(url: str) -> None:
    with pytest.raises(IngestError) as excinfo:
        validate_git_url(url, resolver=_public_resolver)
    assert excinfo.value.status_code == 400


@pytest.mark.parametrize("address", ["10.0.0.5", "192.168.1.10", "127.0.0.1", "169.254.1.1", "::1"])
def test_validate_rejects_non_public_resolution(address: str) -> None:
    with pytest.raises(IngestError) as excinfo:
        validate_git_url("https://github.com/example/project.git", resolver=lambda _h: [address])
    assert excinfo.value.status_code == 400


def test_validate_rejects_unresolvable_host() -> None:
    def _boom(_host: str) -> list[str]:
        raise OSError("no such host")

    with pytest.raises(IngestError):
        validate_git_url("https://nope.example/project.git", resolver=_boom)


# --- API flow with a faked clone ------------------------------------------

CONTENTS = {
    "https://github.com/acme/alpha.git": ("alpha.py", "def alpha_zebra():\n    return 1\n"),
    "https://github.com/globex/beta.git": ("beta.py", "def beta_quokka():\n    return 2\n"),
}


def _fake_clone(url: str, dest: Path, _timeout: int) -> None:
    filename, text = CONTENTS[url]
    dest.mkdir(parents=True)
    (dest / filename).write_text(text, encoding="utf-8")


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setattr(settings, "api_key_hashes", HASHES)
    monkeypatch.setattr(settings, "customer_workspace_root", str(tmp_path / "ws"))
    monkeypatch.setattr(settings, "ingest_max_repo_bytes", 1024 * 1024)
    # ingest_repo resolves these at call time, so fakes apply to the routes.
    monkeypatch.setattr(customer_repos, "clone_repo", _fake_clone)
    monkeypatch.setattr(customer_repos, "_default_resolver", _public_resolver)
    return TestClient(create_app())


def test_ingest_requires_api_key(client: TestClient) -> None:
    response = client.post(
        "/v1/repos/ingest", json={"git_url": "https://github.com/acme/alpha.git"}
    )
    assert response.status_code == 401


def test_ingest_and_search_own_repo(client: TestClient) -> None:
    headers = {"X-API-Key": KEY_A}
    response = client.post(
        "/v1/repos/ingest",
        json={"git_url": "https://github.com/acme/alpha.git"},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    repo_id = response.json()["repo_id"]
    assert response.json()["files_indexed"] == 1

    listed = client.get("/v1/repos", headers=headers)
    assert [r["repo_id"] for r in listed.json()["repos"]] == [repo_id]

    found = client.get(
        "/v1/search", params={"q": "alpha_zebra", "repo_id": repo_id}, headers=headers
    )
    assert found.status_code == 200
    assert found.json()["hits"], "expected a hit in the customer's own repo"
    assert found.json()["root"] == f"customer-repo:{repo_id}"


def test_customer_cannot_search_another_customers_repo(client: TestClient) -> None:
    a = client.post(
        "/v1/repos/ingest",
        json={"git_url": "https://github.com/acme/alpha.git"},
        headers={"X-API-Key": KEY_A},
    )
    b = client.post(
        "/v1/repos/ingest",
        json={"git_url": "https://github.com/globex/beta.git"},
        headers={"X-API-Key": KEY_B},
    )
    assert a.status_code == 200 and b.status_code == 200
    a_repo = a.json()["repo_id"]

    # B asking for A's repo_id: 404, not A's data.
    foreign = client.get(
        "/v1/search",
        params={"q": "alpha_zebra", "repo_id": a_repo},
        headers={"X-API-Key": KEY_B},
    )
    assert foreign.status_code == 404

    # B's list contains only B's repository.
    listed_b = client.get("/v1/repos", headers={"X-API-Key": KEY_B})
    assert [r["repo_id"] for r in listed_b.json()["repos"]] == [b.json()["repo_id"]]


def test_ingest_rejects_http_url(client: TestClient) -> None:
    response = client.post(
        "/v1/repos/ingest",
        json={"git_url": "http://github.com/acme/alpha.git"},
        headers={"X-API-Key": KEY_A},
    )
    assert response.status_code == 400


def test_ingest_enforces_size_limit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(settings, "api_key_hashes", HASHES)
    monkeypatch.setattr(settings, "customer_workspace_root", str(tmp_path / "ws"))
    monkeypatch.setattr(settings, "ingest_max_repo_bytes", 1024)
    small_client = TestClient(create_app())

    def _big_clone(_url: str, dest: Path, _timeout: int) -> None:
        dest.mkdir(parents=True)
        (dest / "big.py").write_text("x = '" + "a" * 5000 + "'\n", encoding="utf-8")

    with pytest.raises(IngestError) as excinfo:
        customer_repos.ingest_repo(
            git_url="https://github.com/acme/alpha.git",
            customer_id="cust-test",
            workspace_root=tmp_path / "ws",
            max_repo_bytes=1024,
            clone_timeout_seconds=10,
            clone_fn=_big_clone,
            resolver=_public_resolver,
        )
    assert excinfo.value.status_code == 413
    assert not list((tmp_path / "ws").rglob("big.py")), "oversize workspace must be deleted"
    assert small_client is not None  # app still builds with a tiny limit configured
