"""Database URL normalization tests.

Hosted Postgres providers (e.g. Neon) issue libpq-style connection strings
whose query parameters asyncpg rejects. ``normalize_database_url`` rewrites
those URLs for asyncpg without touching anything else.
"""

from __future__ import annotations

from urllib.parse import parse_qsl, urlsplit

from apps.api.core.config import normalize_database_url

NEON_URL = (
    "postgresql+asyncpg://user:secret@ep-example.eu-central-1.aws.neon.tech"
    "/aethermind?sslmode=require&channel_binding=require"
)


def _params(url: str) -> dict[str, str]:
    return dict(parse_qsl(urlsplit(url).query))


def test_sslmode_require_becomes_ssl_require() -> None:
    normalized = normalize_database_url(NEON_URL)
    assert _params(normalized)["ssl"] == "require"
    assert "sslmode" not in _params(normalized)


def test_channel_binding_is_removed() -> None:
    normalized = normalize_database_url(NEON_URL)
    assert "channel_binding" not in _params(normalized)


def test_rest_of_url_is_preserved() -> None:
    normalized = normalize_database_url(NEON_URL)
    parts = urlsplit(normalized)
    assert parts.scheme == "postgresql+asyncpg"
    assert parts.hostname == "ep-example.eu-central-1.aws.neon.tech"
    assert parts.username == "user"
    assert parts.password == "secret"
    assert parts.path == "/aethermind"


def test_other_query_params_are_kept() -> None:
    url = "postgresql+asyncpg://u:p@host/db?sslmode=require&connect_timeout=10"
    assert _params(normalize_database_url(url)) == {
        "ssl": "require",
        "connect_timeout": "10",
    }


def test_url_without_libpq_params_is_unchanged() -> None:
    url = "postgresql+asyncpg://aethermind:change-me@localhost:5432/aethermind"
    assert normalize_database_url(url) == url


def test_sqlite_url_is_unchanged() -> None:
    url = "sqlite+aiosqlite:///./test.db"
    assert normalize_database_url(url) == url


def test_sqlite_url_with_query_is_unchanged() -> None:
    url = "sqlite+aiosqlite:///./test.db?sslmode=require"
    assert normalize_database_url(url) == url


def test_sslmode_disable_becomes_ssl_disable() -> None:
    url = "postgresql+asyncpg://u:p@host/db?sslmode=disable"
    assert _params(normalize_database_url(url)) == {"ssl": "disable"}


def test_sslmode_verify_full_carries_over() -> None:
    url = "postgresql://u:p@host/db?sslmode=verify-full"
    assert _params(normalize_database_url(url)) == {"ssl": "verify-full"}
