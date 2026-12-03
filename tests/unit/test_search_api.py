"""Tests for the /v1/search code-retrieval route and the real readiness checks."""

from apps.api.main import create_app
from fastapi.testclient import TestClient


def test_search_returns_hits_for_known_term(client: TestClient) -> None:
    response = client.get("/v1/search", params={"q": "BM25", "k": 3})
    assert response.status_code == 200
    body = response.json()
    assert body["query"] == "BM25"
    assert body["files_indexed"] > 0
    assert body["chunks"] > 0
    assert len(body["hits"]) >= 1
    hit = body["hits"][0]
    assert hit["path"]
    assert hit["start_line"] >= 1
    assert hit["end_line"] >= hit["start_line"]
    assert hit["score"] > 0


def test_search_rejects_empty_query(client: TestClient) -> None:
    response = client.get("/v1/search", params={"q": ""})
    assert response.status_code == 422


def test_readiness_degraded_when_dependencies_unavailable() -> None:
    app = create_app()
    app.state.db_engine = None
    app.state.redis_client = None
    client = TestClient(app)
    response = client.get("/health/ready")
    assert response.status_code == 200
    assert response.json() == {
        "status": "degraded",
        "checks": {"database": "unavailable", "redis": "unavailable"},
    }
