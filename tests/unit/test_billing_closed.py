"""Billing CLOSED by default (Samuel, 2026-12-09).

Payments stay down until AetherMind has an audience: with
``settings.billing_open`` False (the default), every checkout
endpoint refuses cleanly with 503 ``billing_not_open`` — even when
a provider is fully configured — and the plans response reports
nothing purchasable and hands out no checkout configuration.
Reads (plans, history, subscription state) keep working, and the
webhook surface keeps its exact previous behaviour (it is inert:
signature-gated, and no checkout can create anything for it to
fulfil). The provider code paths themselves are exercised with
billing open in test_paddle.py / test_payments.py /
test_subscriptions.py.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from apps.api.core.config import settings
from apps.api.core.security import hash_api_key
from apps.api.main import create_app
from fastapi.testclient import TestClient

ENV_KEY = "am_env_test-key"
HASHES = hash_api_key(ENV_KEY)
PASSWORD = "billing-closed-test-password"
NOTIFICATION_SECRET = "pdl_ntfset_FAKE_NOTIFICATION_SECRET"


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setattr(settings, "api_key_hashes", HASHES)
    monkeypatch.setattr(settings, "customer_workspace_root", str(tmp_path / "ws"))
    # Billing closed is the production default; pin it explicitly.
    monkeypatch.setattr(settings, "billing_open", False)
    # Configure BOTH providers: the refusal must win over a fully
    # configured provider, not just over a missing one.
    monkeypatch.setattr(settings, "paddle_api_key", "pdl_sdbx_FAKE_API_KEY")
    monkeypatch.setattr(settings, "paddle_notification_secret", NOTIFICATION_SECRET)
    monkeypatch.setattr(settings, "paddle_client_token", "test_FAKE_CLIENT_TOKEN")
    monkeypatch.setattr(settings, "paddle_environment", "sandbox")
    monkeypatch.setattr(settings, "paddle_price_starter", "pri_01starterfake")
    monkeypatch.setattr(settings, "paddle_price_pro", "pri_01profake")
    monkeypatch.setattr(settings, "paystack_secret_key", "sk_test_FAKE")
    return TestClient(create_app())


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _token(client: TestClient) -> str:
    body = client.post(
        "/v1/auth/register",
        json={"email": "closed@example.com", "password": PASSWORD},
    ).json()
    return str(body["access_token"])


def _assert_billing_not_open(response: Any) -> None:
    assert response.status_code == 503, response.text
    detail = response.json()["detail"]
    assert detail["error"] == "billing_not_open"
    assert "not open yet" in detail["message"]


def test_all_checkout_endpoints_refuse_while_closed(client: TestClient) -> None:
    token = _token(client)
    _assert_billing_not_open(
        client.post(
            "/v1/auth/billing/paddle/checkout",
            json={"plan": "starter"},
            headers=_bearer(token),
        )
    )
    _assert_billing_not_open(
        client.post(
            "/v1/auth/billing/checkout",
            json={"plan": "starter"},
            headers=_bearer(token),
        )
    )
    _assert_billing_not_open(
        client.post(
            "/v1/auth/billing/googlepay/charge",
            json={"plan": "starter", "payment_token": "tok_fake"},
            headers=_bearer(token),
        )
    )


def test_plans_read_works_but_nothing_is_purchasable(client: TestClient) -> None:
    token = _token(client)
    r = client.get("/v1/auth/billing/plans", headers=_bearer(token))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["billing_open"] is False
    assert all(not p["purchasable"] for p in body["plans"])
    # No checkout configuration is handed out while closed.
    assert body["paddle"] is None
    assert body["paddle_configured"] is False
    assert body["paystack_configured"] is False
    assert body["google_pay"]["available"] is False
    # Plan display itself is unaffected: prices still listed.
    prices = {p["plan"]: p["amount_minor"] for p in body["plans"]}
    assert prices["starter"] > 0 and prices["pro"] > prices["starter"]


def test_history_and_subscription_reads_still_work(client: TestClient) -> None:
    token = _token(client)
    r = client.get("/v1/auth/billing/history", headers=_bearer(token))
    assert r.status_code == 200, r.text
    assert r.json()["transactions"] == []
    assert r.json()["subscription"] is None


def test_webhooks_keep_previous_behaviour_while_closed(client: TestClient) -> None:
    # Signature-gated exactly as before: a badly signed Paddle event
    # is a 401, not a billing_not_open and not a silent accept — the
    # webhook path is inert but intact.
    r = client.post(
        "/v1/auth/billing/paddle/webhook",
        content=b"{}",
        headers={"paddle-signature": "ts=1;h1=badbadbad"},
    )
    assert r.status_code == 401, r.text
