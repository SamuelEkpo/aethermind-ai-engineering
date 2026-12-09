"""Per-user subscription tracking (audit R2): lifecycle sequences.

Paddle webhooks upsert a durable subscription row and the account
tier is DERIVED from the user's current row. These tests drive the
full lifecycle over HTTP — subscribe, renew, past-due, cancel (at
period end and immediate), pause/resume, plan change, re-subscribe —
plus the audit's failure modes: stale redeliveries resurrecting a
cancelled plan, and a late event for a replaced subscription
downgrading a customer who re-subscribed.

Signatures are genuine HMAC-SHA256 over the exact bytes sent, with a
marker secret — the same faking strategy as test_paddle.py.
"""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
import time
from pathlib import Path
from typing import Any

import pytest

try:
    import aiosqlite  # noqa: F401

    _HAS_AIOSQLITE = True
except ImportError:
    _HAS_AIOSQLITE = False
from apps.api.core import auth, persistence
from apps.api.core.config import settings
from apps.api.core.security import hash_api_key
from apps.api.main import create_app
from fastapi.testclient import TestClient
from starlette.requests import Request as StarletteRequest

ENV_KEY = "am_env_test-key"
HASHES = hash_api_key(ENV_KEY)
PASSWORD = "correct horse battery"
NOTIFICATION_SECRET = "pdl_ntfset_FAKE_SECRET"
PRICE_STARTER = "pri_01starterfake"
PRICE_PRO = "pri_01profake"
PRODUCT_STARTER = "pro_01starterfake"
PRODUCT_PRO = "pro_01profake"

T1 = "2026-12-01T00:00:00Z"
T2 = "2026-12-05T00:00:00Z"
T3 = "2026-12-10T00:00:00Z"
T4 = "2026-12-15T00:00:00Z"
PERIOD_1 = {"starts_at": "2026-12-01T00:00:00Z", "ends_at": "2027-01-01T00:00:00Z"}
PERIOD_2 = {"starts_at": "2027-01-01T00:00:00Z", "ends_at": "2027-02-01T00:00:00Z"}


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture()
def app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    monkeypatch.setattr(settings, "api_key_hashes", HASHES)
    monkeypatch.setattr(settings, "customer_workspace_root", str(tmp_path / "ws"))
    # Subscription-lifecycle tests run with billing OPEN; the closed
    # default is covered in test_billing_closed.py.
    monkeypatch.setattr(settings, "billing_open", True)
    monkeypatch.setattr(settings, "paddle_api_key", "pdl_sdbx_FAKE_API_KEY")
    monkeypatch.setattr(settings, "paddle_notification_secret", NOTIFICATION_SECRET)
    monkeypatch.setattr(settings, "paddle_client_token", "test_FAKE_CLIENT_TOKEN")
    monkeypatch.setattr(settings, "paddle_environment", "sandbox")
    monkeypatch.setattr(settings, "paddle_price_starter", PRICE_STARTER)
    monkeypatch.setattr(settings, "paddle_price_pro", PRICE_PRO)
    return create_app()


@pytest.fixture()
def client(app: Any) -> TestClient:
    return TestClient(app)


def _store(app: Any) -> persistence.UserStoreFacade:
    request = StarletteRequest({"type": "http", "app": app, "headers": []})
    return auth.get_user_store(request)


def _register(client: TestClient, email: str = "ada@example.com") -> tuple[str, str]:
    response = client.post("/v1/auth/register", json={"email": email, "password": PASSWORD})
    assert response.status_code == 201, response.text
    token = str(response.json()["access_token"])
    me = client.get("/v1/auth/me", headers=_bearer(token))
    return token, str(me.json()["id"])


def _tier(client: TestClient, token: str) -> str:
    me = client.get("/v1/auth/me", headers=_bearer(token))
    assert me.status_code == 200
    return str(me.json()["tier"])


def _subscription_via_plans(client: TestClient, token: str) -> dict[str, Any] | None:
    plans = client.get("/v1/auth/billing/plans", headers=_bearer(token))
    assert plans.status_code == 200
    return plans.json()["subscription"]


def _sign(body: bytes) -> str:
    stamp = int(time.time())
    digest = hmac.new(
        NOTIFICATION_SECRET.encode(), f"{stamp}:".encode() + body, hashlib.sha256
    ).hexdigest()
    return f"ts={stamp};h1={digest}"


def _post_webhook(client: TestClient, body: bytes) -> Any:
    return client.post(
        "/v1/auth/billing/paddle/webhook",
        content=body,
        headers={"Paddle-Signature": _sign(body), "Content-Type": "application/json"},
    )


def _item(price_id: str, amount: str, product_id: str) -> dict[str, Any]:
    return {
        "price": {
            "id": price_id,
            "product_id": product_id,
            "unit_price": {"amount": amount, "currency_code": "USD"},
        },
        "quantity": 1,
    }


def _sub_event(
    user_id: str,
    *,
    event_type: str = "subscription.activated",
    status: str = "active",
    sub_id: str = "sub_01fake",
    price_id: str = PRICE_PRO,
    amount: str = "4500",
    product_id: str = PRODUCT_PRO,
    occurred_at: str = T1,
    period: dict[str, str] | None = None,
    scheduled_change: dict[str, Any] | None = None,
) -> bytes:
    data: dict[str, Any] = {
        "id": sub_id,
        "status": status,
        "customer_id": "ctm_01fake",
        "custom_data": {"user_id": user_id},
        "items": [_item(price_id, amount, product_id)],
    }
    if period is not None:
        data["current_billing_period"] = period
    if scheduled_change is not None:
        data["scheduled_change"] = scheduled_change
    return json.dumps(
        {
            "event_id": f"evt_{event_type}_{occurred_at}",
            "event_type": event_type,
            "occurred_at": occurred_at,
            "data": data,
        }
    ).encode()


def _txn_event(
    user_id: str,
    *,
    sub_id: str = "sub_01fake",
    price_id: str = PRICE_STARTER,
    amount: str = "1400",
    product_id: str = PRODUCT_STARTER,
    txn_id: str = "txn_01fake",
    occurred_at: str = T1,
    period: dict[str, str] | None = None,
) -> bytes:
    data: dict[str, Any] = {
        "id": txn_id,
        "status": "completed",
        "customer_id": "ctm_01fake",
        "subscription_id": sub_id,
        "currency_code": "USD",
        "custom_data": {"user_id": user_id},
        "items": [_item(price_id, amount, product_id)],
    }
    if period is not None:
        data["billing_period"] = period
    return json.dumps(
        {
            "event_id": f"evt_txn_{txn_id}_{occurred_at}",
            "event_type": "transaction.completed",
            "occurred_at": occurred_at,
            "data": data,
        }
    ).encode()


def _subscribe_pro(client: TestClient, user_id: str, **kwargs: Any) -> None:
    response = _post_webhook(client, _sub_event(user_id, period=PERIOD_1, **kwargs))
    assert response.status_code == 200, response.text


# ---------------------------------------------------------------------------
# Subscribe: record created, tier derived, read paths expose it
# ---------------------------------------------------------------------------


def test_subscribe_creates_record_and_upgrades(client: TestClient) -> None:
    token, user_id = _register(client)
    assert _tier(client, token) == "trial"
    assert _subscription_via_plans(client, token) is None

    _subscribe_pro(client, user_id)
    assert _tier(client, token) == "pro"

    sub = _subscription_via_plans(client, token)
    assert sub is not None
    assert sub["subscription_id"] == "sub_01fake"
    assert sub["customer_id"] == "ctm_01fake"
    assert sub["plan"] == "pro"
    assert sub["status"] == "active"
    assert sub["price_id"] == PRICE_PRO
    assert sub["product_id"] == PRODUCT_PRO
    assert sub["current_period_start"] == PERIOD_1["starts_at"]
    assert sub["current_period_end"] == PERIOD_1["ends_at"]
    assert sub["cancel_at_period_end"] is False

    # /me carries the same state next to the tier; history does too.
    me = client.get("/v1/auth/me", headers=_bearer(token)).json()
    assert me["subscription"]["subscription_id"] == "sub_01fake"
    assert me["subscription"]["status"] == "active"
    history = client.get("/v1/auth/billing/history", headers=_bearer(token)).json()
    assert history["subscription"]["plan"] == "pro"


def test_transaction_completed_creates_record(client: TestClient) -> None:
    token, user_id = _register(client)
    event = _txn_event(user_id, period=PERIOD_1)
    assert _post_webhook(client, event).status_code == 200
    assert _tier(client, token) == "starter"

    sub = _subscription_via_plans(client, token)
    assert sub is not None
    assert sub["subscription_id"] == "sub_01fake"
    assert sub["status"] == "active"  # a completed payment means active
    assert sub["plan"] == "starter"
    assert sub["current_period_end"] == PERIOD_1["ends_at"]


def test_no_subscription_read_paths_are_null(client: TestClient) -> None:
    token, _user_id = _register(client)
    me = client.get("/v1/auth/me", headers=_bearer(token)).json()
    assert me["subscription"] is None
    assert _subscription_via_plans(client, token) is None
    history = client.get("/v1/auth/billing/history", headers=_bearer(token)).json()
    assert history["subscription"] is None


# ---------------------------------------------------------------------------
# Renewal / period tracking
# ---------------------------------------------------------------------------


def test_renewal_extends_period(client: TestClient) -> None:
    token, user_id = _register(client)
    _subscribe_pro(client, user_id)

    renewal = _sub_event(
        user_id,
        event_type="subscription.updated",
        occurred_at=T2,
        period=PERIOD_2,
    )
    assert _post_webhook(client, renewal).status_code == 200
    assert _tier(client, token) == "pro"
    sub = _subscription_via_plans(client, token)
    assert sub is not None
    assert sub["current_period_start"] == PERIOD_2["starts_at"]
    assert sub["current_period_end"] == PERIOD_2["ends_at"]

    # A renewal payment refreshes the period from the transaction too.
    txn = _txn_event(
        user_id,
        price_id=PRICE_PRO,
        amount="4500",
        product_id=PRODUCT_PRO,
        txn_id="txn_renewal",
        occurred_at=T3,
        period={"starts_at": "2027-02-01T00:00:00Z", "ends_at": "2027-03-01T00:00:00Z"},
    )
    assert _post_webhook(client, txn).status_code == 200
    sub = _subscription_via_plans(client, token)
    assert sub is not None
    assert sub["current_period_end"] == "2027-03-01T00:00:00Z"
    assert _tier(client, token) == "pro"


# ---------------------------------------------------------------------------
# Past due: status tracked, existing downgrade rule, recovery re-upgrades
# ---------------------------------------------------------------------------


def test_past_due_then_recovery(client: TestClient) -> None:
    token, user_id = _register(client)
    _subscribe_pro(client, user_id)
    assert _tier(client, token) == "pro"

    past_due = _sub_event(
        user_id, event_type="subscription.past_due", status="past_due", occurred_at=T2
    )
    assert _post_webhook(client, past_due).status_code == 200
    # Existing rule: past-due downgrades immediately (no dunning grace).
    assert _tier(client, token) == "trial"
    sub = _subscription_via_plans(client, token)
    assert sub is not None and sub["status"] == "past_due"

    # Recovery: the next successful payment reactivates + re-upgrades.
    recovery = _txn_event(
        user_id,
        price_id=PRICE_PRO,
        amount="4500",
        product_id=PRODUCT_PRO,
        txn_id="txn_recovery",
        occurred_at=T3,
        period=PERIOD_2,
    )
    assert _post_webhook(client, recovery).status_code == 200
    assert _tier(client, token) == "pro"
    sub = _subscription_via_plans(client, token)
    assert sub is not None and sub["status"] == "active"


# ---------------------------------------------------------------------------
# Cancellation: at period end, then effective; and immediate
# ---------------------------------------------------------------------------


def test_cancel_at_period_end_then_effective(client: TestClient) -> None:
    token, user_id = _register(client)
    _subscribe_pro(client, user_id)

    scheduled = _sub_event(
        user_id,
        event_type="subscription.updated",
        occurred_at=T2,
        period=PERIOD_1,
        scheduled_change={"action": "cancel", "effective_at": PERIOD_1["ends_at"]},
    )
    assert _post_webhook(client, scheduled).status_code == 200
    # Still paid until the period ends: tier kept, intent recorded.
    assert _tier(client, token) == "pro"
    sub = _subscription_via_plans(client, token)
    assert sub is not None
    assert sub["status"] == "active"
    assert sub["cancel_at_period_end"] is True

    effective = _sub_event(
        user_id,
        event_type="subscription.canceled",
        status="canceled",
        occurred_at=T3,
        period=PERIOD_1,
    )
    assert _post_webhook(client, effective).status_code == 200
    assert _tier(client, token) == "trial"
    sub = _subscription_via_plans(client, token)
    assert sub is not None and sub["status"] == "cancelled"


def test_immediate_cancellation(client: TestClient) -> None:
    token, user_id = _register(client)
    _subscribe_pro(client, user_id)
    canceled = _sub_event(
        user_id, event_type="subscription.canceled", status="canceled", occurred_at=T2
    )
    assert _post_webhook(client, canceled).status_code == 200
    assert _tier(client, token) == "trial"
    sub = _subscription_via_plans(client, token)
    assert sub is not None and sub["status"] == "cancelled"


def test_lapsed_cancel_at_period_end_expires_on_read(client: TestClient, app: Any) -> None:
    """Backstop (R2c): the canceled event never arrives; the read path expires it."""
    token, user_id = _register(client)
    store = _store(app)
    store.save_subscription(
        persistence.SubscriptionRecord(
            subscription_id="sub_lapsed",
            user_id=user_id,
            customer_id="ctm_01fake",
            price_id=PRICE_PRO,
            product_id=PRODUCT_PRO,
            plan="pro",
            status="active",
            current_period_start="2026-01-01T00:00:00Z",
            current_period_end="2026-02-01T00:00:00Z",  # long past
            cancel_at_period_end=True,
            last_event_at="2026-01-01T00:00:00Z",
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
        )
    )
    assert store.update_user_tier(user_id, "pro")

    me = client.get("/v1/auth/me", headers=_bearer(token)).json()
    assert me["tier"] == "trial"  # expired by the read-path backstop
    assert me["subscription"]["status"] == "active"  # row itself is untouched truth
    assert me["subscription"]["cancel_at_period_end"] is True


# ---------------------------------------------------------------------------
# Pause / resume
# ---------------------------------------------------------------------------


def test_pause_and_resume(client: TestClient) -> None:
    token, user_id = _register(client)
    _subscribe_pro(client, user_id)

    paused = _sub_event(user_id, event_type="subscription.paused", status="paused", occurred_at=T2)
    assert _post_webhook(client, paused).status_code == 200
    assert _tier(client, token) == "trial"
    sub = _subscription_via_plans(client, token)
    assert sub is not None and sub["status"] == "paused"

    resumed = _sub_event(
        user_id,
        event_type="subscription.resumed",
        status="active",
        occurred_at=T3,
        period=PERIOD_2,
    )
    assert _post_webhook(client, resumed).status_code == 200
    assert _tier(client, token) == "pro"
    sub = _subscription_via_plans(client, token)
    assert sub is not None and sub["status"] == "active"


# ---------------------------------------------------------------------------
# Plan change on the same subscription (provider-side)
# ---------------------------------------------------------------------------


def test_plan_change_starter_to_pro_and_back(client: TestClient) -> None:
    token, user_id = _register(client)
    starter = _sub_event(
        user_id, price_id=PRICE_STARTER, amount="1400", product_id=PRODUCT_STARTER, period=PERIOD_1
    )
    assert _post_webhook(client, starter).status_code == 200
    assert _tier(client, token) == "starter"

    upgrade = _sub_event(
        user_id, event_type="subscription.updated", occurred_at=T2, period=PERIOD_1
    )
    assert _post_webhook(client, upgrade).status_code == 200
    assert _tier(client, token) == "pro"
    sub = _subscription_via_plans(client, token)
    assert sub is not None and sub["plan"] == "pro" and sub["price_id"] == PRICE_PRO

    downgrade = _sub_event(
        user_id,
        event_type="subscription.updated",
        price_id=PRICE_STARTER,
        amount="1400",
        product_id=PRODUCT_STARTER,
        occurred_at=T3,
        period=PERIOD_1,
    )
    assert _post_webhook(client, downgrade).status_code == 200
    assert _tier(client, token) == "starter"


# ---------------------------------------------------------------------------
# Ordering / identity: the audit's R2 failure modes
# ---------------------------------------------------------------------------


def test_stale_redelivery_does_not_resurrect_cancelled_plan(client: TestClient) -> None:
    """Audit case (a): upgrade T1, cancel T2, Paddle retries the T1 upgrade."""
    token, user_id = _register(client)
    activation = _sub_event(user_id, occurred_at=T1, period=PERIOD_1)
    assert _post_webhook(client, activation).status_code == 200
    assert _tier(client, token) == "pro"

    canceled = _sub_event(
        user_id, event_type="subscription.canceled", status="canceled", occurred_at=T2
    )
    assert _post_webhook(client, canceled).status_code == 200
    assert _tier(client, token) == "trial"

    # The stale retry: acknowledged, but nothing changes.
    assert _post_webhook(client, activation).status_code == 200
    assert _tier(client, token) == "trial"
    sub = _subscription_via_plans(client, token)
    assert sub is not None and sub["status"] == "cancelled"


def test_replayed_event_is_idempotent(client: TestClient) -> None:
    token, user_id = _register(client)
    activation = _sub_event(user_id, occurred_at=T1, period=PERIOD_1)
    assert _post_webhook(client, activation).status_code == 200
    first = _subscription_via_plans(client, token)
    assert _post_webhook(client, activation).status_code == 200
    second = _subscription_via_plans(client, token)
    assert _tier(client, token) == "pro"
    assert first is not None and second is not None
    for key in ("subscription_id", "plan", "status", "price_id", "current_period_end"):
        assert second[key] == first[key]


def test_late_event_for_replaced_subscription_does_not_downgrade(client: TestClient) -> None:
    """Audit case (b): old sub cancelled, customer re-subscribes, old events replay."""
    token, user_id = _register(client)
    old_activation = _sub_event(user_id, sub_id="sub_old", occurred_at=T1, period=PERIOD_1)
    assert _post_webhook(client, old_activation).status_code == 200
    old_cancel = _sub_event(
        user_id,
        sub_id="sub_old",
        event_type="subscription.canceled",
        status="canceled",
        occurred_at=T2,
    )
    assert _post_webhook(client, old_cancel).status_code == 200
    assert _tier(client, token) == "trial"

    # Re-subscribe: a NEW subscription id becomes the current row.
    new_activation = _sub_event(user_id, sub_id="sub_new", occurred_at=T3, period=PERIOD_2)
    assert _post_webhook(client, new_activation).status_code == 200
    assert _tier(client, token) == "pro"

    # Late redeliveries for the old subscription (its cancellation,
    # then even its activation) must not touch the tier.
    assert _post_webhook(client, old_cancel).status_code == 200
    assert _tier(client, token) == "pro"
    assert _post_webhook(client, old_activation).status_code == 200
    assert _tier(client, token) == "pro"
    sub = _subscription_via_plans(client, token)
    assert sub is not None and sub["subscription_id"] == "sub_new"


def test_resubscribe_after_cancellation_allowed(client: TestClient) -> None:
    token, user_id = _register(client)
    _subscribe_pro(client, user_id)
    canceled = _sub_event(
        user_id, event_type="subscription.canceled", status="canceled", occurred_at=T2
    )
    assert _post_webhook(client, canceled).status_code == 200
    assert _tier(client, token) == "trial"

    # The purchase guard must let a cancelled customer buy again.
    checkout = client.post(
        "/v1/auth/billing/paddle/checkout", json={"plan": "starter"}, headers=_bearer(token)
    )
    assert checkout.status_code == 200, checkout.text


# ---------------------------------------------------------------------------
# Purchase guard enforced against the record (tier drift)
# ---------------------------------------------------------------------------


def test_checkout_guard_uses_record_when_tier_drifted(client: TestClient, app: Any) -> None:
    token, user_id = _register(client)
    _subscribe_pro(client, user_id)
    assert _tier(client, token) == "pro"

    # Simulate drift: the tier no longer reflects the live Pro
    # subscription (e.g. a manual edit). The tier guard alone would
    # now sell a duplicate/downgrade; the record guard must refuse.
    store = _store(app)
    assert store.update_user_tier(user_id, "trial")
    assert _tier(client, token) == "trial"

    for plan in ("starter", "pro"):
        response = client.post(
            "/v1/auth/billing/paddle/checkout", json={"plan": plan}, headers=_bearer(token)
        )
        assert response.status_code == 400, (plan, response.text)
        assert response.json()["detail"]["error"] == "plan_not_an_upgrade"


# ---------------------------------------------------------------------------
# Persistence: both backends round-trip the record
# ---------------------------------------------------------------------------


def test_inmemory_subscription_roundtrip() -> None:
    backend = persistence.InMemoryBackend()
    facade = persistence.UserStoreFacade(backend)
    record = persistence.SubscriptionRecord(
        subscription_id="sub_x",
        user_id="u-1",
        customer_id="ctm_x",
        price_id=PRICE_PRO,
        product_id=PRODUCT_PRO,
        plan="pro",
        status="active",
        current_period_start=PERIOD_1["starts_at"],
        current_period_end=PERIOD_1["ends_at"],
        cancel_at_period_end=False,
        last_event_at=T1,
        created_at=T1,
        updated_at=T1,
    )
    assert facade.get_current_subscription("u-1") is None
    facade.save_subscription(record)
    assert facade.get_subscription("sub_x") == record
    assert facade.get_current_subscription("u-1") == record
    assert facade.list_subscriptions("u-1") == [record]
    assert facade.list_subscriptions("someone-else") == []


@pytest.mark.skipif(not _HAS_AIOSQLITE, reason="aiosqlite not installed")
def test_database_subscription_roundtrip_and_restart(tmp_path: Path) -> None:
    url = f"sqlite+aiosqlite:///{tmp_path / 'subs.db'}"
    record = persistence.SubscriptionRecord(
        subscription_id="sub_x",
        user_id="u-1",
        customer_id="ctm_x",
        price_id=PRICE_STARTER,
        product_id=PRODUCT_STARTER,
        plan="starter",
        status="past_due",
        current_period_start=PERIOD_1["starts_at"],
        current_period_end=PERIOD_1["ends_at"],
        cancel_at_period_end=True,
        last_event_at=T2,
        created_at=T1,
        updated_at=T2,
    )
    first = persistence.DatabaseBackend(url)
    try:
        facade = persistence.UserStoreFacade(first)
        facade.save_subscription(record)
        # Upsert: same id, newer state wins wholesale.
        updated = dataclasses.replace(record, status="active", last_event_at=T3, updated_at=T3)
        facade.save_subscription(updated)
        assert facade.get_subscription("sub_x") == updated
    finally:
        first.close()

    # Simulated restart: the row survives and is still "current".
    second = persistence.DatabaseBackend(url)
    try:
        facade = persistence.UserStoreFacade(second)
        assert facade.get_current_subscription("u-1") is not None
        current = facade.get_current_subscription("u-1")
        assert current is not None and current.status == "active"
        assert current.cancel_at_period_end is True
    finally:
        second.close()
