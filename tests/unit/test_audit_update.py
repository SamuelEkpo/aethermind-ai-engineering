"""Audit-update pass (2026-12-04, second full audit): regression tests.

Covers the fixes from AUDIT-UPDATE-2026-12-04.md:

- H-2: GitHub Connect tokens encrypted at rest (round-trip, legacy
  plaintext passthrough, startup migration, wrong-key behaviour) and
  revoked at GitHub on disconnect;
- M-7: connect ``state`` is one-time and initiation-bound;
- M-2 (research audit): APP_DEBUG defaults off and production
  refuses to boot with it on;
- L-1 (carried): API security headers on every response;
- H-3 (research audit): readiness retries a cold dependency once
  before reporting it unavailable;
- L-6 (carried): HEAD /health works for uptime probes;
- L-4 (carried): new passwords capped at bcrypt's 72-byte limit,
  while verification of older longer passwords is unchanged;
- research L-2: git clones no longer inherit the full process
  environment;
- push-back: an unappliable patch set is distinguished from an
  empty one, and the parser's no-deletions boundary is pinned.
"""

from __future__ import annotations

import hashlib
import hmac as hmac_mod
import json
import os
import time as time_mod
from pathlib import Path
from typing import Any

import httpx
import pytest
from apps.api.core import auth, customer_repos, github_connect, payments, persistence, token_crypto
from apps.api.core.config import production_debug_error, settings
from apps.api.core.persistence import PaymentTransactionRecord, UserRecord
from apps.api.main import create_app
from apps.api.routes import health as health_routes
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request as StarletteRequest

FAKE_TOKEN = "gho_FAKE_TOKEN_DO_NOT_LEAK"
PASSWORD = "correct horse battery"


# ---------------------------------------------------------------------------
# H-2: token encryption at rest
# ---------------------------------------------------------------------------


def test_token_crypto_roundtrip_and_legacy_passthrough() -> None:
    stored = token_crypto.encrypt_token(FAKE_TOKEN)
    assert stored.startswith("enc:v1:")
    assert FAKE_TOKEN not in stored
    assert token_crypto.decrypt_token(stored) == FAKE_TOKEN
    # Legacy plaintext rows (pre-encryption) read back unchanged.
    assert token_crypto.decrypt_token(FAKE_TOKEN) == FAKE_TOKEN
    # Encrypting an already-encrypted value is a no-op (idempotent saves).
    assert token_crypto.encrypt_token(stored) == stored


def test_token_crypto_wrong_key_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    stored = token_crypto.encrypt_token(FAKE_TOKEN)
    monkeypatch.setattr(settings, "secret_key", "a-completely-different-secret-key-value")
    with pytest.raises(token_crypto.TokenDecryptError):
        token_crypto.decrypt_token(stored)


def _record(user_id: str = "user-1") -> persistence.GitHubConnectionRecord:
    return persistence.GitHubConnectionRecord(
        user_id=user_id,
        github_login="octocat",
        access_token=FAKE_TOKEN,
        scope="repo",
        connected_at="2026-12-04T00:00:00+00:00",
    )


def test_inmemory_store_encrypts_at_rest_and_migrates_legacy() -> None:
    backend = persistence.InMemoryBackend()
    store = persistence.UserStoreFacade(backend)  # type: ignore[arg-type]
    store.save_github_connection(_record())
    raw = backend._github_connections["user-1"]
    assert raw.access_token.startswith("enc:v1:")
    assert FAKE_TOKEN not in raw.access_token
    assert store.get_github_connection("user-1") == _record()

    # A legacy plaintext row (written directly, as the old code did)
    # still reads fine, and the migration rewrites it encrypted.
    legacy = persistence.InMemoryBackend()
    legacy._github_connections["user-2"] = _record("user-2")
    legacy_store = persistence.UserStoreFacade(legacy)  # type: ignore[arg-type]
    assert legacy_store.get_github_connection("user-2") == _record("user-2")
    assert legacy_store.migrate_github_connection_tokens() == 1
    assert legacy._github_connections["user-2"].access_token.startswith("enc:v1:")
    assert legacy_store.migrate_github_connection_tokens() == 0  # idempotent


# ---------------------------------------------------------------------------
# H-2: revocation on disconnect + M-7 one-time state
# ---------------------------------------------------------------------------


def _revoke_client(status_code: int) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        assert request.url.path == "/applications/connect-client-id/token"
        return httpx.Response(status_code, json={})

    return httpx.Client(transport=httpx.MockTransport(handler), base_url="https://api.github.com")


def test_revoke_token_outcomes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "github_connect_client_id", "connect-client-id")
    monkeypatch.setattr(settings, "github_connect_client_secret", "connect-secret")
    assert github_connect.revoke_token(FAKE_TOKEN, client=_revoke_client(204)) is True
    assert github_connect.revoke_token(FAKE_TOKEN, client=_revoke_client(404)) is True
    assert github_connect.revoke_token(FAKE_TOKEN, client=_revoke_client(401)) is False


def test_connect_state_is_one_time_and_initiation_bound() -> None:
    url = github_connect.begin_connect("user-123")
    state = url.rsplit("state=", 1)[-1]
    assert github_connect.consume_connect_state(state) == "user-123"
    # Replay: the same callback URL can never be used twice.
    with pytest.raises(github_connect.GitHubConnectError):
        github_connect.consume_connect_state(state)
    # A well-signed state that no /connect/start call minted (the old
    # behaviour) is rejected: initiation binding, not just signature.
    forged = github_connect.make_state("user-123", nonce="never-registered")
    with pytest.raises(github_connect.GitHubConnectError):
        github_connect.consume_connect_state(forged)
    # A nonce minted for one account cannot complete another's flow.
    url2 = github_connect.begin_connect("user-abc")
    state2 = url2.rsplit("state=", 1)[-1]
    _, nonce2 = github_connect.parse_state_claims(state2)
    swapped = github_connect.make_state("user-123", nonce=nonce2)
    with pytest.raises(github_connect.GitHubConnectError):
        github_connect.consume_connect_state(swapped)


# ---------------------------------------------------------------------------
# M-2: APP_DEBUG guard
# ---------------------------------------------------------------------------


def test_production_debug_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    assert production_debug_error(True) is not None
    assert production_debug_error(False) is None
    monkeypatch.setattr(settings, "app_env", "production")
    monkeypatch.setattr(settings, "secret_key", "prod-secret-" + "x" * 40)
    monkeypatch.setattr(settings, "app_debug", True)
    with pytest.raises(RuntimeError, match="APP_DEBUG"):
        create_app()
    monkeypatch.setattr(settings, "app_debug", False)
    assert create_app() is not None


# ---------------------------------------------------------------------------
# L-1 security headers + L-6 HEAD /health
# ---------------------------------------------------------------------------


@pytest.fixture()
def bare_client() -> TestClient:
    return TestClient(create_app())


def test_security_headers_present(bare_client: TestClient) -> None:
    response = bare_client.get("/health")
    assert response.headers["strict-transport-security"].startswith("max-age=")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["x-frame-options"] == "DENY"
    # Error responses carry them too (middleware is outermost).
    missing = bare_client.get("/v1/usage")
    assert missing.headers["x-content-type-options"] == "nosniff"


def test_head_health_ok(bare_client: TestClient) -> None:
    assert bare_client.head("/health").status_code == 200


# ---------------------------------------------------------------------------
# H-3: readiness patience
# ---------------------------------------------------------------------------


class _FlakyEngine:
    """Fails the first connection attempt, then succeeds (cold wake)."""

    def __init__(self) -> None:
        self.attempts = 0

    def connect(self) -> Any:
        self.attempts += 1
        engine = self

        class _Conn:
            async def __aenter__(self) -> _Conn:
                if engine.attempts == 1:
                    raise ConnectionError("cold wake")
                return self

            async def __aexit__(self, *exc: Any) -> bool:
                return False

            async def execute(self, _stmt: Any) -> None:
                return None

        return _Conn()


class _DeadEngine:
    def connect(self) -> Any:
        raise ConnectionError("down")


@pytest.mark.asyncio
async def test_readiness_db_check_retries_cold_wake() -> None:
    engine = _FlakyEngine()
    assert await health_routes._check_db(engine) == "ok"
    assert engine.attempts == 2
    assert await health_routes._check_db(_DeadEngine()) == "unavailable"
    assert await health_routes._check_db(None) == "unavailable"


# ---------------------------------------------------------------------------
# L-4: bcrypt 72-byte cap for new passwords; verification unchanged
# ---------------------------------------------------------------------------


def test_password_byte_cap() -> None:
    auth.validate_password("a" * 72)  # exactly at the byte limit: fine
    with pytest.raises(HTTPException) as excinfo:
        auth.validate_password("a" * 73)
    assert "72 bytes" in str(excinfo.value.detail)
    # Multibyte characters count by UTF-8 bytes, not characters.
    with pytest.raises(HTTPException):
        auth.validate_password("é" * 40)  # 40 chars, 80 bytes
    # Verification is untouched: a password set before the cap (longer
    # than 72 bytes) still verifies against its own hash.
    long_pw = "p" * 100
    assert auth.verify_password(long_pw, auth.hash_password(long_pw)) is True


# ---------------------------------------------------------------------------
# Research L-2: clone environment whitelist
# ---------------------------------------------------------------------------


class _FakeProc:
    returncode = 0

    def __init__(self) -> None:
        self.killed = False

    def communicate(self, timeout: float | None = None) -> tuple[str, str]:
        return ("", "")

    def kill(self) -> None:
        self.killed = True


def test_clone_env_whitelist(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SECRET_KEY", "must-not-leak-into-git")
    monkeypatch.setenv("DATABASE_URL", "must-not-leak-into-git")
    captured: dict[str, Any] = {}

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeProc:
        captured.update(kwargs)
        return _FakeProc()

    monkeypatch.setattr(customer_repos.subprocess, "Popen", fake_popen)
    customer_repos.clone_repo(
        "https://github.com/octocat/app.git",
        tmp_path / "dest",
        30,
        env_extra=customer_repos.github_auth_env(FAKE_TOKEN),
    )
    env = captured["env"]
    assert "SECRET_KEY" not in env and "DATABASE_URL" not in env
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraheader"
    assert "PATH" in env  # git still gets what it needs
    assert os.environ["SECRET_KEY"] == "must-not-leak-into-git"  # parent untouched


def test_clone_killed_when_it_outgrows_cap(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    dest = tmp_path / "dest"
    proc = _FakeProc()

    import subprocess as _sp

    def communicate(timeout: float | None = None) -> tuple[str, str]:
        if not proc.killed:
            dest.mkdir(parents=True, exist_ok=True)
            (dest / "big.bin").write_bytes(b"x" * 2048)
            raise _sp.TimeoutExpired(cmd="git", timeout=0.5)
        return ("", "")

    proc.communicate = communicate  # type: ignore[method-assign]
    monkeypatch.setattr(customer_repos.subprocess, "Popen", lambda cmd, **kw: proc)
    with pytest.raises(customer_repos.IngestError) as excinfo:
        customer_repos.clone_repo("https://github.com/octocat/app.git", dest, 30, max_bytes=1024)
    assert excinfo.value.status_code == 413
    assert proc.killed is True


# ---------------------------------------------------------------------------
# Push-back boundaries (characterisation of audited behaviour)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Purchase-journey hardening (second round: webhook ACK semantics,
# tier-write self-heal, subscription price check, downgrade guard,
# signature tolerance, price-id config validation)
# ---------------------------------------------------------------------------

PADDLE_SECRET = "<redacted>"
PRICE_STARTER_X = "pri_01starterfake"
PRICE_PRO_X = "pri_01profake"
PW = "correct horse battery staple"


def _paddle_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    from apps.api.core.security import hash_api_key

    monkeypatch.setattr(settings, "api_key_hashes", hash_api_key("am_env_test-key"))
    monkeypatch.setattr(settings, "customer_workspace_root", str(tmp_path / "ws"))
    monkeypatch.setattr(settings, "paddle_api_key", "pdl_sdbx_FAKE")
    monkeypatch.setattr(settings, "paddle_notification_secret", PADDLE_SECRET)
    monkeypatch.setattr(settings, "paddle_client_token", "test_FAKE")
    monkeypatch.setattr(settings, "paddle_environment", "sandbox")
    monkeypatch.setattr(settings, "paddle_price_starter", PRICE_STARTER_X)
    monkeypatch.setattr(settings, "paddle_price_pro", PRICE_PRO_X)
    # These tests exercise provider behaviour with billing OPEN;
    # the closed-by-default switch is covered in test_billing_closed.py.
    monkeypatch.setattr(settings, "billing_open", True)
    return TestClient(create_app())


def _sign_at(body: bytes, ts: int) -> str:
    digest = hmac_mod.new(
        PADDLE_SECRET.encode(), f"{ts}:".encode() + body, hashlib.sha256
    ).hexdigest()
    return f"ts={ts};h1={digest}"


def _sign_paddle(body: bytes) -> str:
    return _sign_at(body, int(time_mod.time()))


def _post_paddle(client: TestClient, event: dict) -> Any:
    body = json.dumps(event).encode()
    return client.post(
        "/v1/auth/billing/paddle/webhook",
        content=body,
        headers={"paddle-signature": _sign_paddle(body), "Content-Type": "application/json"},
    )


def _register_p(client: TestClient, email: str = "ada@example.com") -> dict[str, Any]:
    r = client.post("/v1/auth/register", json={"email": email, "password": PW})
    assert r.status_code == 201, r.text
    return r.json()


def _tier_of(client: TestClient, token: str) -> str:
    me = client.get("/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    return str(me.json()["tier"])


def _sub_event(user_id: str, *, price_id: str, amount: str, status: str = "active") -> dict:
    return {
        "event_id": "evt_test_1",
        "event_type": "subscription.activated",
        "occurred_at": "2026-12-04T00:00:00Z",
        "data": {
            "id": "sub_01fake",
            "status": status,
            "custom_data": {"user_id": user_id},
            "items": [
                {
                    "price": {
                        "id": price_id,
                        "unit_price": {"amount": amount, "currency_code": "USD"},
                    },
                    "quantity": 1,
                }
            ],
        },
    }


def test_signature_tolerance_covers_cold_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "paddle_notification_secret", PADDLE_SECRET)
    body = b'{"event_type":"transaction.completed"}'
    now = 1_700_000_000
    header = _sign_at(body, now)
    # 5s (the old SDK tolerance), 60s and 299s pass; an hour does not.
    assert payments.verify_paddle_signature(body, header, now=now + 5) is True
    assert payments.verify_paddle_signature(body, header, now=now + 60) is True
    assert payments.verify_paddle_signature(body, header, now=now + 299) is True
    assert payments.verify_paddle_signature(body, header, now=now + 3600) is False


def test_paddle_configured_requires_distinct_price_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "paddle_api_key", "k")
    monkeypatch.setattr(settings, "paddle_notification_secret", "s")
    monkeypatch.setattr(settings, "paddle_client_token", "t")
    monkeypatch.setattr(settings, "paddle_price_starter", "pri_same")
    monkeypatch.setattr(settings, "paddle_price_pro", "pri_same")
    assert settings.paddle_configured is False
    monkeypatch.setattr(settings, "paddle_price_pro", "pri_other")
    assert settings.paddle_configured is True


def test_webhook_503_when_user_lookup_fails_transiently(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = _paddle_client(monkeypatch, tmp_path)
    _register_p(client)

    def boom(subscription_id: str) -> dict:
        raise HTTPException(status_code=502, detail="provider down")

    monkeypatch.setattr(payments, "paddle_get_subscription", boom)
    event = _sub_event("whoever", price_id=PRICE_PRO_X, amount="4500")
    del event["data"]["custom_data"]  # force the API fallback path
    response = _post_paddle(client, event)
    # NOT a 200 ACK: Paddle must redeliver once its API recovers.
    assert response.status_code == 503


def test_subscription_event_amount_mismatch_never_upgrades(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = _paddle_client(monkeypatch, tmp_path)
    body = _register_p(client)
    token = body["access_token"]
    me = client.get("/v1/auth/me", headers={"Authorization": f"Bearer {token}"}).json()
    # Pro price id but a $1 unit price: the subscription path must
    # apply the same amount check as the transaction path.
    event = _sub_event(me["id"], price_id=PRICE_PRO_X, amount="100")
    response = _post_paddle(client, event)
    assert response.status_code == 200
    assert _tier_of(client, token) == "trial"


def test_checkout_refuses_non_upgrade_purchase(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = _paddle_client(monkeypatch, tmp_path)
    body = _register_p(client)
    token = body["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    me = client.get("/v1/auth/me", headers=headers).json()
    # Upgrade the account to Pro via a legitimate subscription event.
    r = _post_paddle(client, _sub_event(me["id"], price_id=PRICE_PRO_X, amount="4500"))
    assert r.status_code == 200
    assert _tier_of(client, token) == "pro"
    # Buying Starter now would be a paid downgrade; buying Pro again
    # a duplicate subscription. Both are refused with a clear 400.
    for plan in ("starter", "pro"):
        r = client.post("/v1/auth/billing/paddle/checkout", json={"plan": plan}, headers=headers)
        assert r.status_code == 400, (plan, r.text)
        assert r.json()["detail"]["error"] == "plan_not_an_upgrade"


def test_fulfil_paid_transaction_self_heals_tier_on_replay(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "customer_workspace_root", str(tmp_path / "ws"))
    app = create_app()
    request = StarletteRequest({"type": "http", "app": app, "headers": []})
    store = auth.get_user_store(request)
    user = UserRecord(
        id="u-heal",
        email="heal@example.com",
        password_hash="x",
        tier="trial",
        created_at="2026-12-01T00:00:00+00:00",
        is_active=True,
    )
    assert store.create_user(user)
    # A transaction already marked paid whose tier write never landed
    # (the stranded state the self-heal exists for).
    store.save_payment_transaction(
        PaymentTransactionRecord(
            reference="txn_heal",
            user_id="u-heal",
            provider="paddle",
            plan="pro",
            amount_minor=4500,
            currency="USD",
            status="paid",
            created_at="2026-12-04T00:00:00+00:00",
            paid_at="2026-12-04T00:00:00+00:00",
        )
    )
    result = payments.fulfil_paid_transaction(request, "txn_heal")
    assert result is not None and result.status == "paid"
    healed = store.get_user_by_id("u-heal")
    assert healed is not None and healed.tier == "pro"


def test_agent_patches_cannot_express_file_deletion(tmp_path: Path) -> None:
    """Known product limitation, pinned so it stays a conscious choice:
    the diff parser refuses deletion diffs (``+++ /dev/null``), so the
    agent can never propose deleting a file — and push-back therefore
    has no deletions to propagate. Enabling deletions end-to-end is a
    feature decision, not a bug fix (see the audit report)."""
    from apps.api.core.agent import parse_unified_diff

    deletion = "--- a/gone.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-y = 2\n"
    assert parse_unified_diff(deletion) is None


def test_changed_file_contents_distinguishes_unappliable_patch(tmp_path: Path) -> None:
    from apps.api.core.agent import PatchProposal, changed_file_contents
    from packages.code_intelligence import RepoIndex

    (tmp_path / "edit.py").write_text("z = 3\n", encoding="utf-8")
    index = RepoIndex.build(tmp_path)
    bad = PatchProposal(
        file="edit.py",
        diff="--- a/edit.py\n+++ b/edit.py\n@@ -1 +1 @@\n-z = WRONG\n+z = 33\n",
        explanation="context does not match",
    )
    assert changed_file_contents(index, [bad]) is None
    good = PatchProposal(
        file="edit.py",
        diff="--- a/edit.py\n+++ b/edit.py\n@@ -1 +1 @@\n-z = 3\n+z = 33\n",
        explanation="bump",
    )
    assert changed_file_contents(index, [good]) == {"edit.py": "z = 33\n"}
