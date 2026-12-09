"""SSRF guard + browser harness honesty (T11, §10).

Loopback/private/link-local targets are refused by default — by IP
literal (no DNS involved) and by resolution. A missing browser is an
honest ``BrowserUnavailable``, never a fabricated capture.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from apps.api.core import browser_harness
from apps.api.core.browser_harness import (
    BrowserUnavailable,
    VisualTargetError,
    capture_screenshot,
    validate_redirect_chain,
    validate_target_url,
)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8000/admin",
        "http://localhost:8000/",
        "https://10.0.0.5/",
        "https://192.168.1.10/page",
        "http://172.16.0.9/",
        "http://[::1]/",
        "http://169.254.169.254/latest/meta-data/",
        "ftp://example.com/file",
        "file:///etc/passwd",
        "https://user:pass@example.com/",
    ],
)
def test_dangerous_targets_are_refused(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        browser_harness, "_resolve_ips", lambda host: ["127.0.0.1"] if host == "localhost" else []
    )
    with pytest.raises(VisualTargetError):
        validate_target_url(url)


def test_public_target_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser_harness, "_resolve_ips", lambda host: ["93.184.216.34"])
    assert validate_target_url("https://example.com/") == "https://example.com/"


def test_mixed_resolution_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    # One public + one private answer: DNS rebinding bait — refuse.
    monkeypatch.setattr(browser_harness, "_resolve_ips", lambda host: ["93.184.216.34", "10.1.2.3"])
    with pytest.raises(VisualTargetError):
        validate_target_url("https://sneaky.example.com/")


def test_allow_private_flag_is_explicit_opt_in() -> None:
    assert validate_target_url("http://127.0.0.1:9000/", allow_private=True)


def test_unresolvable_host_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(host: str) -> list[str]:
        raise OSError("name or service not known")

    monkeypatch.setattr(browser_harness, "_resolve_ips", _boom)
    with pytest.raises(VisualTargetError):
        validate_target_url("https://nonexistent.invalid/")


class _FakeResponse:
    status_code = 302

    def __init__(self) -> None:
        self.headers = {"location": "http://127.0.0.1:8000/secret"}


class _FakeClient:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    def __enter__(self) -> _FakeClient:
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def get(self, url: str, headers: Any = None) -> _FakeResponse:
        return _FakeResponse()


def test_redirect_into_loopback_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    monkeypatch.setattr(httpx, "Client", _FakeClient)
    monkeypatch.setattr(browser_harness, "_resolve_ips", lambda host: ["93.184.216.34"])
    with pytest.raises(VisualTargetError):
        validate_redirect_chain("https://example.com/redirect")


def test_missing_browser_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser_harness, "find_browser", lambda: None)
    with pytest.raises(BrowserUnavailable):
        capture_screenshot("https://example.com/", width=800, height=600)


@pytest.mark.skipif(browser_harness.find_browser() is None, reason="no local chromium")
def test_real_capture_of_local_page(tmp_path: Path) -> None:
    page = tmp_path / "page.html"
    page.write_text("<html><body style='background:#3366cc'><h1>Hi</h1></body></html>")
    png = capture_screenshot(page.as_uri(), width=800, height=600)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(png) > 1000
