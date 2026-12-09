"""Billing: Paddle (active provider) checkout, webhooks, selection.

Paddle is faked the Skyline/test_payments way: genuine HMAC-SHA256
signatures computed locally over the exact bytes sent, the API
adapter exercised through httpx MockTransport, and no real keys —
the notification secret is a marker string. Paystack stays dormant
throughout except in the provider-selection test, where both are
configured and Paddle must win.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from apps.api.core import payments
from apps.api.core.config import settings
from apps.api.core.security import hash_api_key
from apps.api.main import create_app
from fastapi.testclient import TestClient

ENV_KEY = "am_env_test-key"
HASHES = hash_api_key(ENV_KEY)
PASSWORD = "correct horse battery"
NOTIFICATION_SECRET = "pdl_ntfset_FAKE_SECRET"
PRICE_STARTER = "pri_01starterfake"
PRICE_PRO = "pri_01profake"


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setattr(settings, "api_key_hashes", HASHES)
    monkeypatch.setattr(settings, "customer_workspace_root", str(tmp_path / "ws"))
    # These tests exercise provider behaviour with billing OPEN;
    # the closed-by-default switch is covered in test_billing_closed.py.
    monkeypatch.setattr(settings, "billing_open", True)
    return TestClient(create_app())


def _configure_paddle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "paddle_api_key", "pdl_sdbx_FAKE_API_KEY")
    monkeypatch.setattr(settings, "paddle_notification_secret", NOTIFICATION_SECRET)
    monkeypatch.setattr(settings, "paddle_client_token", "test_FAKE_CLIENT_TOKEN")
    monkeypatch.setattr(settings, "paddle_environment", "sandbox")
    monkeypatch.setattr(settings, "paddle_price_starter", PRICE_STARTER)
    monkeypatch.setattr(settings, "paddle_price_pro", PRICE_PRO)


@pytest.fixture()
def paddle_client(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> TestClient:
    _configure_paddle(monkeypatch)
    return client


def _register(client: TestClient, email: str = "ada@example.com") -> dict[str, Any]:
    response = client.post("/v1/auth/register", json={"email": email, "password": PASSWORD})
    assert response.status_code == 201, response.text
    return response.json()


def _me(client: TestClient, token: str) -> dict[str, Any]:
    me = client.get("/v1/auth/me", headers=_bearer(token))
    assert me.status_code == 200
    return me.json()


def _tier(client: TestClient, token: str) -> str:
    return str(_me(client, token)["tier"])


def _sign(body: bytes, *, ts: int | None = None, secret: str = NOTIFICATION_SECRET) -> str:
    stamp = int(time.time()) if ts is None else ts
    digest = hmac.new(secret.encode(), f"{stamp}:".encode() + body, hashlib.sha256).hexdigest()
    return f"ts={stamp};h1={digest}"


def _post_webhook(client: TestClient, body: bytes, header: str | None = None) -> Any:
    return client.post(
        "/v1/auth/billing/paddle/webhook",
        content=body,
        headers={
            "Paddle-Signature": _sign(body) if header is None else header,
            "Content-Type": "application/json",
        },
    )


def _item(price_id: str, amount: str) -> dict[str, Any]:
    return {
        "price": {"id": price_id, "unit_price": {"amount": amount, "currency_code": "USD"}},
        "quantity": 1,
    }


def _txn_event(
    user_id: str,
    *,
    price_id: str = PRICE_STARTER,
    amount: str = "1400",
    txn_id: str = "txn_01fake",
) -> bytes:
    return json.dumps(
        {
            "event_id": "evt_01fake",
            "event_type": "transaction.completed",
            "occurred_at": "2026-12-04T00:00:00Z",
            "data": {
                "id": txn_id,
                "status": "completed",
                "customer_id": "ctm_01fake",
                "subscription_id": "sub_01fake",
                "currency_code": "USD",
                "custom_data": {"user_id": user_id},
                "items": [_item(price_id, amount)],
                "details": {"totals": {"grand_total": amount, "currency_code": "USD"}},
            },
        }
    ).encode()


def _sub_event(
    user_id: str | None,
    *,
    event_type: str = "subscription.activated",
    status: str = "active",
    price_id: str = PRICE_PRO,
    amount: str = "4500",
) -> bytes:
    data: dict[str, Any] = {
        "id": "sub_01fake",
        "status": status,
        "customer_id": "ctm_01fake",
        "items": [_item(price_id, amount)],
    }
    if user_id is not None:
        data["custom_data"] = {"user_id": user_id}
    return json.dumps(
        {
            "event_id": "evt_02fake",
            "event_type": event_type,
            "occurred_at": "2026-12-04T00:00:00Z",
            "data": data,
        }
    ).encode()


# ---------------------------------------------------------------------------
# Signature verification (unit)
# ---------------------------------------------------------------------------


def test_paddle_signature_verification(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "paddle_notification_secret", NOTIFICATION_SECRET)
    body = b'{"event_type":"transaction.completed"}'
    now = 1_700_000_000
    good = _sign(body, ts=now)
    assert payments.verify_paddle_signature(body, good, now=now) is True
    # Tampered body, wrong secret, missing pieces.
    assert payments.verify_paddle_signature(body + b" ", good, now=now) is False
    assert (
        payments.verify_paddle_signature(body, _sign(body, ts=now, secret="nope"), now=now) is False
    )
    assert payments.verify_paddle_signature(body, None, now=now) is False
    assert payments.verify_paddle_signature(body, "garbage", now=now) is False
    assert payments.verify_paddle_signature(body, "ts=abc;h1=00", now=now) is False
    # Replay protection: outside Paddle's SDK tolerance (5s).
    assert payments.verify_paddle_signature(body, good, now=now + 3600) is False
    assert payments.verify_paddle_signature(body, good, now=now + 5) is True
    # Secret rotation: several h1 values, any one may match.
    rotated = good + ";h1=" + "0" * 64
    assert payments.verify_paddle_signature(body, rotated, now=now) is True


def test_paddle_price_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure_paddle(monkeypatch)
    assert payments.paddle_plan_for_price_id(PRICE_STARTER) == "starter"
    assert payments.paddle_plan_for_price_id(PRICE_PRO) == "pro"
    assert payments.paddle_plan_for_price_id("pri_unknown") is None
    assert payments.paddle_plan_for_price_id("") is None
    assert payments.paddle_price_id_for_plan("starter") == PRICE_STARTER
    assert payments.paddle_price_id_for_plan("pro") == PRICE_PRO


def test_paddle_get_subscription_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure_paddle(monkeypatch)
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers["Authorization"]
        return httpx.Response(
            200, json={"data": {"id": "sub_01fake", "custom_data": {"user_id": "u-1"}}}
        )

    http = httpx.Client(transport=httpx.MockTransport(handler))
    result = payments.paddle_get_subscription("sub_01fake", client=http)
    assert result["custom_data"]["user_id"] == "u-1"
    assert seen["url"] == "https://sandbox-api.paddle.com/subscriptions/sub_01fake"
    assert seen["auth"] == "Bearer pdl_sdbx_FAKE_API_KEY"


# ---------------------------------------------------------------------------
# Not configured: honest 503s, no charge path
# ---------------------------------------------------------------------------


def test_paddle_not_configured_is_honest(client: TestClient) -> None:
    body = _register(client)
    token = body["access_token"]
    plans = client.get("/v1/auth/billing/plans", headers=_bearer(token))
    assert plans.status_code == 200
    data = plans.json()
    assert data["provider"] is None
    assert data["paddle_configured"] is False
    assert data["paddle"] is None

    checkout = client.post(
        "/v1/auth/billing/paddle/checkout",
        json={"plan": "starter"},
        headers=_bearer(token),
    )
    assert checkout.status_code == 503
    assert checkout.json()["detail"]["error"] == "payments_not_configured"

    webhook = client.post(
        "/v1/auth/billing/paddle/webhook",
        content=b"{}",
        headers={"Content-Type": "application/json"},
    )
    assert webhook.status_code == 503


# ---------------------------------------------------------------------------
# Configured: checkout params + provider selection
# ---------------------------------------------------------------------------


def test_paddle_checkout_endpoint(paddle_client: TestClient) -> None:
    body = _register(paddle_client)
    token = body["access_token"]
    user_id = _me(paddle_client, token)["id"]

    plans = paddle_client.get("/v1/auth/billing/plans", headers=_bearer(token))
    data = plans.json()
    assert data["provider"] == "paddle"
    assert data["paddle_configured"] is True
    assert data["paddle"]["environment"] == "sandbox"
    assert data["paddle"]["client_token"] == "test_FAKE_CLIENT_TOKEN"
    assert data["paddle"]["price_starter"] == PRICE_STARTER
    assert data["paddle"]["price_pro"] == PRICE_PRO

    response = paddle_client.post(
        "/v1/auth/billing/paddle/checkout",
        json={"plan": "pro"},
        headers=_bearer(token),
    )
    assert response.status_code == 200, response.text
    cfg = response.json()
    assert cfg["price_id"] == PRICE_PRO
    assert cfg["environment"] == "sandbox"
    assert cfg["client_token"] == "test_FAKE_CLIENT_TOKEN"
    assert cfg["customer_email"] == "ada@example.com"
    assert cfg["custom_data"] == {"user_id": user_id}

    custom = paddle_client.post(
        "/v1/auth/billing/paddle/checkout",
        json={"plan": "custom"},
        headers=_bearer(token),
    )
    assert custom.status_code == 400


def test_paddle_wins_over_paystack_when_both_configured(
    paddle_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "paystack_secret_key", "sk_test_FAKE")
    body = _register(paddle_client)
    token = body["access_token"]

    plans = paddle_client.get("/v1/auth/billing/plans", headers=_bearer(token))
    assert plans.json()["provider"] == "paddle"
    assert plans.json()["paystack_configured"] is True  # dormant, still reported

    legacy = paddle_client.post(
        "/v1/auth/billing/checkout", json={"plan": "starter"}, headers=_bearer(token)
    )
    assert legacy.status_code == 400
    assert legacy.json()["detail"]["error"] == "provider_is_paddle"
    history = paddle_client.get("/v1/auth/billing/history", headers=_bearer(token))
    assert history.json()["transactions"] == []  # no Paystack charge was started


# ---------------------------------------------------------------------------
# Webhooks: fulfilment, idempotency, downgrades
# ---------------------------------------------------------------------------


def test_webhook_transaction_completed_upgrades_and_records(paddle_client: TestClient) -> None:
    body = _register(paddle_client)
    token = body["access_token"]
    user_id = _me(paddle_client, token)["id"]
    assert _tier(paddle_client, token) == "trial"

    event = _txn_event(user_id)
    webhook = _post_webhook(paddle_client, event)
    assert webhook.status_code == 200
    assert _tier(paddle_client, token) == "starter"

    history = paddle_client.get("/v1/auth/billing/history", headers=_bearer(token))
    rows = history.json()["transactions"]
    assert len(rows) == 1
    assert rows[0]["provider"] == "paddle"
    assert rows[0]["reference"] == "txn_01fake"
    assert rows[0]["status"] == "paid"
    assert rows[0]["amount_minor"] == 1400
    paid_at = rows[0]["paid_at"]
    assert paid_at

    # Replayed delivery: idempotent — still one row, same paid_at.
    again = _post_webhook(paddle_client, event)
    assert again.status_code == 200
    history = paddle_client.get("/v1/auth/billing/history", headers=_bearer(token))
    rows = history.json()["transactions"]
    assert len(rows) == 1 and rows[0]["paid_at"] == paid_at
    assert _tier(paddle_client, token) == "starter"


def test_webhook_bad_signature_rejected(paddle_client: TestClient) -> None:
    body = _register(paddle_client)
    token = body["access_token"]
    user_id = _me(paddle_client, token)["id"]
    event = _txn_event(user_id)
    webhook = _post_webhook(paddle_client, event, header=_sign(event, secret="wrong"))
    assert webhook.status_code == 401
    assert _tier(paddle_client, token) == "trial"


def test_webhook_stale_timestamp_rejected(paddle_client: TestClient) -> None:
    body = _register(paddle_client)
    token = body["access_token"]
    user_id = _me(paddle_client, token)["id"]
    event = _txn_event(user_id)
    stale = _sign(event, ts=int(time.time()) - 3600)
    webhook = _post_webhook(paddle_client, event, header=stale)
    assert webhook.status_code == 401
    assert _tier(paddle_client, token) == "trial"


def test_webhook_unknown_price_never_upgrades(paddle_client: TestClient) -> None:
    body = _register(paddle_client)
    token = body["access_token"]
    user_id = _me(paddle_client, token)["id"]
    event = _txn_event(user_id, price_id="pri_01notours", amount="999999")
    webhook = _post_webhook(paddle_client, event)
    assert webhook.status_code == 200  # acknowledged, not fulfilled
    assert _tier(paddle_client, token) == "trial"
    history = paddle_client.get("/v1/auth/billing/history", headers=_bearer(token))
    assert history.json()["transactions"] == []


def test_webhook_amount_mismatch_never_upgrades(paddle_client: TestClient) -> None:
    body = _register(paddle_client)
    token = body["access_token"]
    user_id = _me(paddle_client, token)["id"]
    # Right price id, but the catalog unit price is not the plan price.
    event = _txn_event(user_id, amount="100")
    webhook = _post_webhook(paddle_client, event)
    assert webhook.status_code == 200
    assert _tier(paddle_client, token) == "trial"
    history = paddle_client.get("/v1/auth/billing/history", headers=_bearer(token))
    assert history.json()["transactions"] == []


def test_webhook_subscription_activated_sets_plan_tier(paddle_client: TestClient) -> None:
    body = _register(paddle_client)
    token = body["access_token"]
    user_id = _me(paddle_client, token)["id"]
    webhook = _post_webhook(paddle_client, _sub_event(user_id))
    assert webhook.status_code == 200
    assert _tier(paddle_client, token) == "pro"


def test_webhook_subscription_canceled_downgrades(paddle_client: TestClient) -> None:
    body = _register(paddle_client)
    token = body["access_token"]
    user_id = _me(paddle_client, token)["id"]
    assert _post_webhook(paddle_client, _txn_event(user_id)).status_code == 200
    assert _tier(paddle_client, token) == "starter"

    canceled = _sub_event(
        user_id,
        event_type="subscription.canceled",
        status="canceled",
        price_id=PRICE_STARTER,
        amount="1400",
    )
    assert _post_webhook(paddle_client, canceled).status_code == 200
    assert _tier(paddle_client, token) == "trial"


def test_webhook_subscription_past_due_downgrades(paddle_client: TestClient) -> None:
    body = _register(paddle_client)
    token = body["access_token"]
    user_id = _me(paddle_client, token)["id"]
    assert _post_webhook(paddle_client, _txn_event(user_id)).status_code == 200
    assert _tier(paddle_client, token) == "starter"

    past_due = _sub_event(
        user_id,
        event_type="subscription.past_due",
        status="past_due",
        price_id=PRICE_STARTER,
        amount="1400",
    )
    assert _post_webhook(paddle_client, past_due).status_code == 200
    assert _tier(paddle_client, token) == "trial"


def test_webhook_subscription_paused_downgrades(paddle_client: TestClient) -> None:
    # Audit-update: subscription.paused used to fall into the ignored
    # bucket, so a paused subscription kept its paid tier forever.
    body = _register(paddle_client)
    token = body["access_token"]
    user_id = _me(paddle_client, token)["id"]
    assert _post_webhook(paddle_client, _txn_event(user_id)).status_code == 200
    assert _tier(paddle_client, token) == "starter"

    paused = _sub_event(
        user_id,
        event_type="subscription.paused",
        status="paused",
        price_id=PRICE_STARTER,
        amount="1400",
    )
    assert _post_webhook(paddle_client, paused).status_code == 200
    assert _tier(paddle_client, token) == "trial"


def test_webhook_subscription_without_custom_data_uses_api(
    paddle_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = _register(paddle_client)
    token = body["access_token"]
    user_id = _me(paddle_client, token)["id"]
    monkeypatch.setattr(
        payments,
        "paddle_get_subscription",
        lambda sub_id, client=None: {"id": sub_id, "custom_data": {"user_id": user_id}},
    )
    webhook = _post_webhook(paddle_client, _sub_event(None))
    assert webhook.status_code == 200
    assert _tier(paddle_client, token) == "pro"


def test_webhook_unhandled_event_acknowledged(paddle_client: TestClient) -> None:
    body = _register(paddle_client)
    token = body["access_token"]
    event = json.dumps({"event_type": "customer.created", "data": {"id": "ctm_01fake"}}).encode()
    webhook = _post_webhook(paddle_client, event)
    assert webhook.status_code == 200
    assert _tier(paddle_client, token) == "trial"
