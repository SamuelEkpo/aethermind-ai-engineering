"""Billing: Paystack checkout/webhook/callback, Google Pay boundary.

Paystack and Stripe are faked with httpx MockTransport at the adapter
level and by monkeypatching adapter functions at the route level —
the Skyline Phase 6 mock pattern. No real keys: the test secret is a
marker string used to compute genuine HMAC signatures locally.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from apps.api.core import payments
from apps.api.core.config import settings
from apps.api.core.persistence import PaymentTransactionRecord
from apps.api.core.security import hash_api_key
from apps.api.main import create_app
from fastapi.testclient import TestClient

ENV_KEY = "am_env_test-key"
HASHES = hash_api_key(ENV_KEY)
SECRET = "sk_test_FAKE_SECRET"
PASSWORD = "correct horse battery"


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setattr(settings, "api_key_hashes", HASHES)
    monkeypatch.setattr(settings, "customer_workspace_root", str(tmp_path / "ws"))
    # Provider-behaviour tests run with billing OPEN; the closed
    # default is covered in test_billing_closed.py.
    monkeypatch.setattr(settings, "billing_open", True)
    return TestClient(create_app())


def _register(client: TestClient, email: str = "ada@example.com") -> dict[str, Any]:
    response = client.post("/v1/auth/register", json={"email": email, "password": PASSWORD})
    assert response.status_code == 201, response.text
    return response.json()


def _tier(client: TestClient, token: str) -> str:
    me = client.get("/v1/auth/me", headers=_bearer(token))
    assert me.status_code == 200
    return str(me.json()["tier"])


def _sign(body: bytes) -> str:
    return hmac.new(SECRET.encode(), body, hashlib.sha512).hexdigest()


def _event(reference: str, amount: int = 1400, currency: str = "USD") -> bytes:
    return json.dumps(
        {
            "event": "charge.success",
            "data": {
                "reference": reference,
                "amount": amount,
                "currency": currency,
                "status": "success",
            },
        }
    ).encode()


# ---------------------------------------------------------------------------
# Adapter level (MockTransport)
# ---------------------------------------------------------------------------


def _record(reference: str = "am_ref123") -> PaymentTransactionRecord:
    return PaymentTransactionRecord(
        reference=reference,
        user_id="user-1",
        provider="paystack",
        plan="starter",
        amount_minor=1400,
        currency="USD",
        status="initialized",
        created_at="2026-12-04T00:00:00+00:00",
        paid_at=None,
    )


def test_paystack_initialize_via_mock_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "paystack_secret_key", SECRET)
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers["Authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "status": True,
                "data": {"authorization_url": "https://checkout.paystack.com/abc"},
            },
        )

    http = httpx.Client(transport=httpx.MockTransport(handler))
    url = payments.paystack_initialize(email="ada@example.com", record=_record(), client=http)
    assert url == "https://checkout.paystack.com/abc"
    assert seen["auth"] == f"Bearer {SECRET}"
    assert seen["body"]["amount"] == 1400
    assert seen["body"]["reference"] == "am_ref123"
    assert seen["body"]["channels"] == ["card"]


def test_paystack_initialize_google_pay_channel_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "paystack_secret_key", SECRET)
    monkeypatch.setattr(settings, "paystack_google_pay_channel", True)
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"data": {"authorization_url": "https://x"}})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    payments.paystack_initialize(email="a@b.c", record=_record(), client=http)
    assert seen["body"]["channels"] == ["card", "google_pay"]


def test_signature_verification(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "paystack_secret_key", SECRET)
    body = b'{"event":"charge.success"}'
    good = hmac.new(SECRET.encode(), body, hashlib.sha512).hexdigest()
    assert payments.verify_paystack_signature(body, good) is True
    assert payments.verify_paystack_signature(body, "deadbeef") is False
    assert payments.verify_paystack_signature(body, None) is False


def test_check_amount() -> None:
    record = _record()
    assert payments.check_amount(
        record, {"amount": 1400, "currency": "USD", "reference": "am_ref123"}
    )
    assert not payments.check_amount(
        record, {"amount": 100, "currency": "USD", "reference": "am_ref123"}
    )
    assert not payments.check_amount(
        record, {"amount": 1400, "currency": "NGN", "reference": "am_ref123"}
    )
    assert not payments.check_amount(
        record, {"amount": "x", "currency": "USD", "reference": "am_ref123"}
    )


# ---------------------------------------------------------------------------
# Route level: not configured
# ---------------------------------------------------------------------------


def test_checkout_not_configured_is_honest(client: TestClient) -> None:
    body = _register(client)
    plans = client.get("/v1/auth/billing/plans", headers=_bearer(body["access_token"]))
    assert plans.status_code == 200
    data = plans.json()
    assert data["paystack_configured"] is False
    assert data["google_pay_via_paystack"] is False
    assert data["google_pay"]["available"] is False
    by_plan = {p["plan"]: p for p in data["plans"]}
    assert by_plan["starter"]["amount_minor"] == 1400
    assert by_plan["pro"]["amount_minor"] == 4500
    assert by_plan["custom"]["purchasable"] is False

    checkout = client.post(
        "/v1/auth/billing/checkout",
        json={"plan": "starter"},
        headers=_bearer(body["access_token"]),
    )
    assert checkout.status_code == 503
    assert checkout.json()["detail"]["error"] == "payments_not_configured"


def test_googlepay_charge_not_configured(client: TestClient) -> None:
    body = _register(client)
    charge = client.post(
        "/v1/auth/billing/googlepay/charge",
        json={"plan": "starter", "payment_token": "tok_fake"},
        headers=_bearer(body["access_token"]),
    )
    assert charge.status_code == 503
    assert charge.json()["detail"]["error"] == "google_pay_not_configured"
    history = client.get("/v1/auth/billing/history", headers=_bearer(body["access_token"]))
    assert history.json()["transactions"] == []  # no charge was attempted or recorded


# ---------------------------------------------------------------------------
# Route level: Paystack configured (adapter faked)
# ---------------------------------------------------------------------------


@pytest.fixture()
def paid_client(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> TestClient:
    monkeypatch.setattr(settings, "paystack_secret_key", SECRET)
    monkeypatch.setattr(
        payments,
        "paystack_initialize",
        lambda *, email, record, client=None: "https://checkout.paystack.com/fake",
    )
    return client


def _checkout(client: TestClient, token: str, plan: str = "starter") -> str:
    response = client.post("/v1/auth/billing/checkout", json={"plan": plan}, headers=_bearer(token))
    assert response.status_code == 200, response.text
    return str(response.json()["reference"])


def test_checkout_and_webhook_happy_path_upgrades_tier(paid_client: TestClient) -> None:
    body = _register(paid_client)
    token = body["access_token"]
    assert _tier(paid_client, token) == "trial"
    reference = _checkout(paid_client, token)

    history = paid_client.get("/v1/auth/billing/history", headers=_bearer(token))
    assert history.json()["transactions"][0]["status"] == "initialized"

    event = _event(reference)
    webhook = paid_client.post(
        "/v1/auth/billing/paystack/webhook",
        content=event,
        headers={"x-paystack-signature": _sign(event), "Content-Type": "application/json"},
    )
    assert webhook.status_code == 200
    assert _tier(paid_client, token) == "starter"
    history = paid_client.get("/v1/auth/billing/history", headers=_bearer(token))
    assert history.json()["transactions"][0]["status"] == "paid"
    paid_at = history.json()["transactions"][0]["paid_at"]
    assert paid_at

    # Duplicate delivery: idempotent — still 200, nothing changes.
    again = paid_client.post(
        "/v1/auth/billing/paystack/webhook",
        content=event,
        headers={"x-paystack-signature": _sign(event), "Content-Type": "application/json"},
    )
    assert again.status_code == 200
    history = paid_client.get("/v1/auth/billing/history", headers=_bearer(token))
    rows = history.json()["transactions"]
    assert len(rows) == 1 and rows[0]["paid_at"] == paid_at


def test_webhook_bad_signature_rejected(paid_client: TestClient) -> None:
    body = _register(paid_client)
    reference = _checkout(paid_client, body["access_token"])
    event = _event(reference)
    webhook = paid_client.post(
        "/v1/auth/billing/paystack/webhook",
        content=event,
        headers={"x-paystack-signature": "0" * 128, "Content-Type": "application/json"},
    )
    assert webhook.status_code == 401
    assert _tier(paid_client, body["access_token"]) == "trial"


def test_webhook_amount_mismatch_does_not_upgrade(paid_client: TestClient) -> None:
    body = _register(paid_client)
    reference = _checkout(paid_client, body["access_token"])
    event = _event(reference, amount=100)  # paid, but not the plan price
    webhook = paid_client.post(
        "/v1/auth/billing/paystack/webhook",
        content=event,
        headers={"x-paystack-signature": _sign(event), "Content-Type": "application/json"},
    )
    assert webhook.status_code == 200  # acknowledged, but not fulfilled
    assert _tier(paid_client, body["access_token"]) == "trial"
    history = paid_client.get("/v1/auth/billing/history", headers=_bearer(body["access_token"]))
    assert history.json()["transactions"][0]["status"] == "initialized"


def test_callback_verify_upgrades_and_mismatch_fails(
    paid_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = _register(paid_client)
    token = body["access_token"]
    reference = _checkout(paid_client, token, plan="pro")
    monkeypatch.setattr(
        payments,
        "paystack_verify",
        lambda ref, client=None: {
            "status": "success",
            "amount": 4500,
            "currency": "USD",
            "reference": ref,
        },
    )
    callback = paid_client.get(
        "/v1/auth/billing/paystack/callback",
        params={"reference": reference},
        follow_redirects=False,
    )
    assert callback.status_code == 302
    assert callback.headers["location"].endswith("#payment=success")
    assert _tier(paid_client, token) == "pro"

    # Second transaction, provider says success but wrong amount.
    # (A fresh account: the first user is now Pro, and the audit
    # update's downgrade guard rightly refuses them a Starter
    # checkout — that behaviour has its own test.)
    token2 = _register(paid_client, "grace@example.com")["access_token"]
    reference2 = _checkout(paid_client, token2, plan="starter")
    monkeypatch.setattr(
        payments,
        "paystack_verify",
        lambda ref, client=None: {
            "status": "success",
            "amount": 1,
            "currency": "USD",
            "reference": ref,
        },
    )
    callback2 = paid_client.get(
        "/v1/auth/billing/paystack/callback",
        params={"reference": reference2},
        follow_redirects=False,
    )
    assert callback2.headers["location"].endswith("#payment=failed")


def test_checkout_custom_plan_rejected(paid_client: TestClient) -> None:
    body = _register(paid_client)
    response = paid_client.post(
        "/v1/auth/billing/checkout",
        json={"plan": "custom"},
        headers=_bearer(body["access_token"]),
    )
    assert response.status_code == 400


# ---------------------------------------------------------------------------
# Google Pay via configured processor (Stripe faked)
# ---------------------------------------------------------------------------


def test_googlepay_charge_with_processor(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "google_pay_enabled", True)
    monkeypatch.setattr(settings, "google_pay_processor", "stripe")
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_fake")
    monkeypatch.setattr(settings, "stripe_publishable_key", "pk_test_fake")
    body = _register(client)
    token = body["access_token"]

    plans = client.get("/v1/auth/billing/plans", headers=_bearer(token))
    assert plans.json()["google_pay"]["available"] is True
    assert plans.json()["google_pay"]["gateway_merchant_id"] == "pk_test_fake"

    monkeypatch.setattr(
        payments, "stripe_charge_google_pay_token", lambda *, token_id, record, client=None: True
    )
    charge = client.post(
        "/v1/auth/billing/googlepay/charge",
        json={"plan": "pro", "payment_token": "tok_googlepay"},
        headers=_bearer(token),
    )
    assert charge.status_code == 200, charge.text
    assert charge.json()["status"] == "paid"
    assert _tier(client, token) == "pro"

    monkeypatch.setattr(
        payments, "stripe_charge_google_pay_token", lambda *, token_id, record, client=None: False
    )
    # A fresh account for the failing charge: the first user is now
    # Pro and the downgrade guard refuses them a Starter purchase.
    token2 = _register(client, "grace@example.com")["access_token"]
    failed = client.post(
        "/v1/auth/billing/googlepay/charge",
        json={"plan": "starter", "payment_token": "tok_bad"},
        headers=_bearer(token2),
    )
    assert failed.status_code == 502
    history = client.get("/v1/auth/billing/history", headers=_bearer(token))
    statuses = sorted(t["status"] for t in history.json()["transactions"])
    assert statuses == ["paid"]
    history2 = client.get("/v1/auth/billing/history", headers=_bearer(token2))
    assert [t["status"] for t in history2.json()["transactions"]] == ["failed"]


def test_stripe_charge_adapter_via_mock_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_fake")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/payment_methods":
            return httpx.Response(200, json={"id": "pm_123"})
        if request.url.path == "/v1/payment_intents":
            return httpx.Response(200, json={"status": "succeeded"})
        return httpx.Response(404, json={})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    assert (
        payments.stripe_charge_google_pay_token(token_id="tok_x", record=_record(), client=http)
        is True
    )
