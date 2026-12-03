"""API protection tests: API-key auth, rate limiting, and CORS on /v1/*.

Auth is configured with SHA-256 hashes only (as in production); the
plaintext keys below exist solely inside this test module.
"""

from __future__ import annotations

import pytest
from apps.api.core.config import settings
from apps.api.core.security import hash_api_key
from apps.api.main import create_app
from fastapi.testclient import TestClient

KEY_A = "am_acme_test-key-a"
KEY_B = "am_globex_test-key-b"
HASHES = f"{hash_api_key(KEY_A)},{hash_api_key(KEY_B)}"


def _client(monkeypatch: pytest.MonkeyPatch, **overrides: object) -> TestClient:
    """Build an app with the given settings overrides and return its client."""
    config: dict[str, object] = {
        "api_key_hashes": HASHES,
        "rate_limit_enabled": True,
        "rate_limit_requests": 100,
        "rate_limit_window_seconds": 60,
        "cors_allowed_origins": "",
    }
    config.update(overrides)
    for name, value in config.items():
        monkeypatch.setattr(settings, name, value)
    return TestClient(create_app())


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    return _client(monkeypatch)


# --- API-key auth -------------------------------------------------------


def test_missing_key_returns_401(client: TestClient) -> None:
    response = client.get("/v1/models")
    assert response.status_code == 401
    assert "Missing API key" in response.json()["detail"]


def test_wrong_key_returns_401(client: TestClient) -> None:
    response = client.get("/v1/models", headers={"X-API-Key": "am_acme_wrong"})
    assert response.status_code == 401
    assert "Invalid API key" in response.json()["detail"]


def test_valid_key_returns_200(client: TestClient) -> None:
    response = client.get("/v1/models", headers={"X-API-Key": KEY_A})
    assert response.status_code == 200
    assert response.json() == {"models": []}


def test_second_configured_key_also_works(client: TestClient) -> None:
    response = client.get("/v1/models", headers={"X-API-Key": KEY_B})
    assert response.status_code == 200


def test_public_routes_stay_open_without_key(client: TestClient) -> None:
    assert client.get("/health").status_code == 200
    # Readiness is deliberately public (load balancers / uptime monitors);
    # it exposes only coarse dependency status. See core/security.py.
    assert client.get("/health/ready").status_code == 200
    assert client.get("/docs").status_code == 200
    assert client.get("/openapi.json").status_code == 200


def test_auth_disabled_allows_requests_and_marks_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    open_client = _client(monkeypatch, api_key_hashes="")
    response = open_client.get("/v1/models")
    assert response.status_code == 200
    # Disabled auth must be observable, never silently implied.
    assert response.headers.get("X-AetherMind-Auth") == "disabled"


# --- Rate limiting --------------------------------------------------------


def test_rate_limit_returns_429_after_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    limited = _client(monkeypatch, rate_limit_requests=3)
    headers = {"X-API-Key": KEY_A}
    for _ in range(3):
        assert limited.get("/v1/models", headers=headers).status_code == 200
    response = limited.get("/v1/models", headers=headers)
    assert response.status_code == 429
    assert "Rate limit exceeded" in response.json()["detail"]
    assert int(response.headers["Retry-After"]) >= 1


def test_rate_limit_is_per_key(monkeypatch: pytest.MonkeyPatch) -> None:
    limited = _client(monkeypatch, rate_limit_requests=2)
    for _ in range(2):
        assert limited.get("/v1/models", headers={"X-API-Key": KEY_A}).status_code == 200
    assert limited.get("/v1/models", headers={"X-API-Key": KEY_A}).status_code == 429
    # A different key has its own bucket.
    assert limited.get("/v1/models", headers={"X-API-Key": KEY_B}).status_code == 200


def test_rate_limit_can_be_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    unlimited = _client(monkeypatch, rate_limit_enabled=False, rate_limit_requests=1)
    headers = {"X-API-Key": KEY_A}
    for _ in range(3):
        assert unlimited.get("/v1/models", headers=headers).status_code == 200


# --- CORS -----------------------------------------------------------------


def test_cors_allows_configured_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    cors_client = _client(monkeypatch, cors_allowed_origins="https://app.example.com")
    response = cors_client.get(
        "/v1/models",
        headers={"X-API-Key": KEY_A, "Origin": "https://app.example.com"},
    )
    assert response.status_code == 200
    assert response.headers.get("access-control-allow-origin") == "https://app.example.com"


def test_cors_headers_present_on_401(monkeypatch: pytest.MonkeyPatch) -> None:
    # CORS is the outermost middleware: browser clients must be able to
    # read auth errors, not just successful responses.
    cors_client = _client(monkeypatch, cors_allowed_origins="https://app.example.com")
    response = cors_client.get("/v1/models", headers={"Origin": "https://app.example.com"})
    assert response.status_code == 401
    assert response.headers.get("access-control-allow-origin") == "https://app.example.com"


def test_cors_omits_header_for_unconfigured_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cors_client = _client(monkeypatch, cors_allowed_origins="https://app.example.com")
    response = cors_client.get(
        "/v1/models",
        headers={"X-API-Key": KEY_A, "Origin": "https://evil.example.com"},
    )
    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers


def test_cors_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    cors_client = _client(monkeypatch, cors_allowed_origins="https://app.example.com")
    response = cors_client.options(
        "/v1/models",
        headers={
            "Origin": "https://app.example.com",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "x-api-key",
        },
    )
    assert response.status_code == 200
    assert response.headers.get("access-control-allow-origin") == "https://app.example.com"
