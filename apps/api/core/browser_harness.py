"""Headless-browser harness for Visual Testing Intelligence (T11).

In the spirit of :mod:`apps.api.core.sandbox`: a bounded,
timeout-guarded, fail-closed component. It drives a Chromium binary
(the production image installs Debian's ``chromium``; locally a
Puppeteer-cached ``chrome-headless-shell`` is also accepted) with the
one-shot ``--screenshot`` mode — no long-lived browser process, no
CDP session to leak. When no browser binary exists at runtime the
harness reports unavailable and the caller records an honest
``unavailable`` run; a screenshot is never fabricated.

SSRF (§10): a visual-test target is a server-side request to an
arbitrary URL, so targets are validated before the browser launches:

- scheme must be http/https, no embedded credentials;
- the host must resolve (all A/AAAA answers) exclusively to public
  addresses — loopback, private, link-local, multicast, reserved and
  unspecified addresses are refused by default. The
  ``VISUAL_TEST_ALLOW_PRIVATE_TARGETS`` env flag relaxes this for
  local development only; it is never set in production;
- the redirect chain is walked once with httpx and every hop is
  re-validated, so a public URL cannot bounce the browser into the
  LAN. (Residual: DNS rebinding between the check and the browser's
  own resolution cannot be fully closed without a controlled
  resolver; the browser runs with no credentials, no cookies and a
  fresh profile, and holds no platform secrets in its environment.)
"""

from __future__ import annotations

import glob
import ipaddress
import os
import shutil
import socket
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import structlog

from apps.api.core.sandbox import _run_capped, clean_env

log = structlog.get_logger(__name__)

_CAPTURE_TIMEOUT_SECONDS = 45
_MAX_REDIRECTS = 5

_BROWSER_CANDIDATES = (
    "chromium",
    "chromium-browser",
    "google-chrome",
    "google-chrome-stable",
    "chrome-headless-shell",
    "chrome",
)


class VisualTargetError(ValueError):
    """The target URL is invalid or refused by the SSRF guard."""


class BrowserUnavailable(Exception):
    """No usable browser binary exists on this host."""


def allow_private_targets() -> bool:
    return os.environ.get("VISUAL_TEST_ALLOW_PRIVATE_TARGETS", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def find_browser() -> str | None:
    """Locate a Chromium binary: env override, PATH, Puppeteer cache."""
    override = os.environ.get("VISUAL_BROWSER_BIN", "").strip()
    if override and Path(override).is_file():
        return override
    for name in _BROWSER_CANDIDATES:
        found = shutil.which(name)
        if found:
            return found
    cache = Path.home() / ".cache" / "puppeteer"
    patterns = (
        "chrome-headless-shell/*/chrome-headless-shell-linux64/chrome-headless-shell",
        "chrome/*/chrome-linux64/chrome",
    )
    for pattern in patterns:
        for match in sorted(glob.glob(str(cache / pattern))):
            if Path(match).is_file():
                return match
    return None


def _resolve_ips(host: str) -> list[str]:
    """All A/AAAA answers for ``host`` (isolated for tests)."""
    infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    return sorted({str(info[4][0]) for info in infos})


def _ip_is_public(ip_text: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_text)
    except ValueError:
        return False
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_target_url(url: str, *, allow_private: bool | None = None) -> str:
    """Validate ``url`` against the SSRF guard; returns it unchanged.

    Raises :class:`VisualTargetError` with a plain reason on refusal.
    """
    if allow_private is None:
        allow_private = allow_private_targets()
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https"):
        raise VisualTargetError("target URL must use http or https")
    if parts.username or parts.password:
        raise VisualTargetError("target URL must not embed credentials")
    host = parts.hostname
    if not host:
        raise VisualTargetError("target URL has no host")
    if allow_private:
        return url
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        addresses = [str(literal)]
    else:
        try:
            addresses = _resolve_ips(host)
        except OSError as exc:
            raise VisualTargetError(f"target host does not resolve: {exc}") from exc
    if not addresses:
        raise VisualTargetError("target host does not resolve")
    for address in addresses:
        if not _ip_is_public(address):
            raise VisualTargetError(
                f"target host resolves to a non-public address ({address}); "
                "loopback/private/link-local targets are refused"
            )
    return url


def validate_redirect_chain(url: str, *, allow_private: bool | None = None) -> None:
    """Walk the redirect chain once, re-validating every hop.

    A hop into a non-public address raises :class:`VisualTargetError`.
    Transport failures are ignored here — the browser capture surfaces
    its own honest failure; this walk exists only to catch redirects
    the initial validation cannot see.
    """
    import httpx

    current = url
    try:
        with httpx.Client(timeout=10.0, follow_redirects=False) as client:
            for _ in range(_MAX_REDIRECTS):
                response = client.get(current, headers={"User-Agent": "AetherMind-VisualTest"})
                if response.status_code not in (301, 302, 303, 307, 308):
                    return
                location = response.headers.get("location")
                if not location:
                    return
                current = urljoin(current, location)
                validate_target_url(current, allow_private=allow_private)
    except VisualTargetError:
        raise
    except Exception:  # preflight is best-effort; capture reports real failures
        return


def capture_screenshot(
    url: str,
    *,
    width: int,
    height: int,
    timeout_seconds: int = _CAPTURE_TIMEOUT_SECONDS,
) -> bytes:
    """Capture a viewport screenshot of ``url`` as PNG bytes.

    Raises :class:`BrowserUnavailable` when no browser exists and
    :class:`VisualTargetError` (a ValueError) or RuntimeError when the
    capture itself fails — never returns a fabricated image.
    """
    browser = find_browser()
    if browser is None:
        raise BrowserUnavailable(
            "no Chromium binary is available on this host "
            "(install chromium or set VISUAL_BROWSER_BIN)"
        )
    import tempfile

    with tempfile.TemporaryDirectory(prefix="aethermind-visual-") as tmp:
        out_path = Path(tmp) / "capture.png"
        profile = Path(tmp) / "profile"
        argv = [
            browser,
            "--headless",
            "--no-sandbox",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--disable-extensions",
            "--hide-scrollbars",
            "--force-device-scale-factor=1",
            f"--user-data-dir={profile}",
            f"--window-size={width},{height}",
            f"--screenshot={out_path}",
            "--virtual-time-budget=15000",
            url,
        ]
        result = _run_capped(argv, env=clean_env(Path(tmp)), timeout=timeout_seconds)
        if result.timed_out:
            raise RuntimeError(f"browser capture timed out after {timeout_seconds}s")
        if not out_path.is_file() or out_path.stat().st_size == 0:
            detail = result.output.strip()[-300:] if result.output else "no output"
            raise RuntimeError(f"browser capture produced no screenshot: {detail}")
        data = out_path.read_bytes()
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise RuntimeError("browser capture did not produce a PNG image")
    log.info("visual_capture_ok", url=url, width=width, height=height, bytes=len(data))
    return data


__all__ = [
    "BrowserUnavailable",
    "VisualTargetError",
    "allow_private_targets",
    "capture_screenshot",
    "find_browser",
    "validate_redirect_chain",
    "validate_target_url",
]
