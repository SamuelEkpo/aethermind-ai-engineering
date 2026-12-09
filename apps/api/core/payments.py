"""Billing: plan upgrades via Paddle (active), Paystack (dormant),
and Google Pay via Stripe.

Provider-agnostic shape, following the pattern Samuel's Skyline Air
Phase 6 established: an adapter per provider behind env-gated config,
server-side amount verification, HMAC-verified webhooks, and
idempotent fulfilment. With no provider configured, the billing
endpoints report "not configured" — there is no dormant charge path.

**Paddle is the active provider** (Samuel's decision, 2026-12-04,
after the Paystack activation stalled). Paddle Billing is a merchant
of record: Paddle runs the checkout (Paddle.js overlay in the
dashboard), holds the subscription, and handles sales tax/VAT — the
prices live in Paddle's catalog as price objects, and this module
maps the two configured price ids to the Starter/Pro plans. The
checkout's ``custom_data`` carries the AetherMind account id; Paddle
copies it onto the transaction and the subscription, which is how
signed webhooks fulfil against the right account. The Paystack
adapter below is dormant legacy: kept, not deleted, and only used
when Paddle is not configured.

Plans (settled pricing, docs/market-sale.md §2): Starter $14/mo and
Pro $45/mo are purchasable; Custom is contact-only and has no
checkout. A verified payment upgrades the customer's account tier in
the user store, which is the same tier the quota system prices their
API keys by — so the upgrade takes effect immediately, with the
transaction row as the audit record.

Subscription state is tracked per user (audit R2): Paddle webhook
events upsert a durable subscription row (id, customer, price, plan,
status, current period, cancel-at-period-end, last applied event
timestamp) and the tier is derived from the current row — see the
"Paddle subscription tracking" section below.

Google Pay: Google Pay never charges a card itself — it tokenises
through a payment processor. Two genuine routes exist here:

1. **Paystack hosted checkout (primary).** Paystack supports Google
   Pay (businesses in NG/KE/GH/ZA, Visa/Mastercard): once the channel
   is enabled in the Paystack Dashboard it appears inside the same
   hosted checkout this module already initialises, running on
   Paystack's own Google merchant profile — no Google Console setup
   for the merchant. ``PAYSTACK_GOOGLE_PAY_CHANNEL=true`` makes
   initialisation offer the ``google_pay`` channel alongside ``card``;
   payment then flows through the exact same verify/webhook
   fulfilment as a card payment.
2. **Standalone button via Stripe (alternative processor).** The web
   button (tokenisation spec gateway "stripe") returns a Stripe token
   id and the server creates a PaymentIntent with it. Button and
   charge endpoint exist only when that processor is configured
   (``GOOGLE_PAY_*`` + ``STRIPE_*`` env); production use additionally
   needs domain registration with Stripe and, for a hand-rolled
   button, Google's own merchant approval — see
   docs/payments-setup.md.

Nothing about Google Pay is faked: unconfigured means the endpoint
says so and no charge is attempted.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
import structlog
from fastapi import HTTPException, Request

from apps.api.core import auth
from apps.api.core.config import settings
from apps.api.core.persistence import PaymentTransactionRecord, SubscriptionRecord

log = structlog.get_logger(__name__)

# plan -> (amount in minor units, currency). USD cents, matching the
# published $ pricing. Custom is deliberately absent: no checkout.
PLANS: dict[str, tuple[int, str]] = {
    "starter": (1400, "USD"),
    "pro": (4500, "USD"),
}


@dataclass(frozen=True)
class PlanInfo:
    plan: str
    amount_minor: int
    currency: str


def plan_info(plan: str) -> PlanInfo:
    try:
        amount, currency = PLANS[plan]
    except KeyError:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown or non-purchasable plan '{plan}'. Purchasable: starter, pro.",
        ) from None
    return PlanInfo(plan=plan, amount_minor=amount, currency=currency)


def new_reference() -> str:
    return f"am_{secrets.token_urlsafe(24)}"


def _now() -> str:
    return datetime.now(UTC).isoformat()


# ---------------------------------------------------------------------------
# Fulfilment (shared by webhook, callback verify, and Google Pay)
# ---------------------------------------------------------------------------


def fulfil_paid_transaction(request: Request, reference: str) -> PaymentTransactionRecord | None:
    """Mark a transaction paid and upgrade the user's tier — idempotently.

    Returns the transaction, or None when the reference is unknown.
    A transaction already marked paid is returned unchanged and the
    tier upgrade is NOT re-applied: webhook retries and duplicate
    deliveries are expected and must be no-ops.
    """
    store = auth.get_user_store(request)
    record = store.get_payment_transaction(reference)
    if record is None:
        return None
    if record.status == "paid":
        # Self-heal: if the tier write of the original fulfilment did
        # not land (see below), a replay repairs it instead of
        # no-op'ing over a paid-but-not-upgraded account.
        user = store.get_user_by_id(record.user_id)
        if user is not None and user.tier != record.plan:
            store.update_user_tier(record.user_id, record.plan)
            log.warning(
                "payment_fulfilment_tier_repaired",
                reference=reference,
                plan=record.plan,
                user_id=record.user_id,
            )
        return record
    paid = PaymentTransactionRecord(
        reference=record.reference,
        user_id=record.user_id,
        provider=record.provider,
        plan=record.plan,
        amount_minor=record.amount_minor,
        currency=record.currency,
        status="paid",
        created_at=record.created_at,
        paid_at=_now(),
    )
    store.save_payment_transaction(paid)
    if not store.update_user_tier(record.user_id, record.plan):
        # The money side is recorded; the tier write failed (unknown
        # or vanished account). Loud log + the replay self-heal above
        # keeps this recoverable rather than silently stranded.
        log.error(
            "payment_fulfilled_tier_write_failed",
            reference=reference,
            provider=record.provider,
            plan=record.plan,
            user_id=record.user_id,
        )
    log.info(
        "payment_fulfilled",
        reference=reference,
        provider=record.provider,
        plan=record.plan,
        user_id=record.user_id,
    )
    return paid


def mark_failed(request: Request, reference: str) -> None:
    store = auth.get_user_store(request)
    record = store.get_payment_transaction(reference)
    if record is None or record.status == "paid":
        return
    store.save_payment_transaction(
        PaymentTransactionRecord(
            reference=record.reference,
            user_id=record.user_id,
            provider=record.provider,
            plan=record.plan,
            amount_minor=record.amount_minor,
            currency=record.currency,
            status="failed",
            created_at=record.created_at,
            paid_at=None,
        )
    )


def create_transaction(
    request: Request, *, user_id: str, provider: str, plan: str
) -> PaymentTransactionRecord:
    info = plan_info(plan)
    record = PaymentTransactionRecord(
        reference=new_reference(),
        user_id=user_id,
        provider=provider,
        plan=plan,
        amount_minor=info.amount_minor,
        currency=info.currency,
        status="initialized",
        created_at=_now(),
        paid_at=None,
    )
    auth.get_user_store(request).save_payment_transaction(record)
    return record


# ---------------------------------------------------------------------------
# Paystack adapter
# ---------------------------------------------------------------------------


def _http_client(client: httpx.Client | None) -> httpx.Client:
    return client if client is not None else httpx.Client(timeout=30.0)


def paystack_initialize(
    *,
    email: str,
    record: PaymentTransactionRecord,
    client: httpx.Client | None = None,
) -> str:
    """Create a Paystack transaction; return the checkout URL."""
    http = _http_client(client)
    try:
        response = http.post(
            f"{settings.paystack_base_url}/transaction/initialize",
            json={
                "email": email,
                "amount": record.amount_minor,
                "currency": record.currency,
                "reference": record.reference,
                "callback_url": (
                    f"{settings.api_public_base_url}/v1/auth/billing/paystack/callback"
                ),
                # google_pay only alongside card, and only once the
                # operator has enabled the channel in Paystack's
                # dashboard (PAYSTACK_GOOGLE_PAY_CHANNEL) — Paystack
                # rejects/needs the channel active on the account.
                "channels": (
                    ["card", "google_pay"] if settings.paystack_google_pay_channel else ["card"]
                ),
                "metadata": {"plan": record.plan, "user_id": record.user_id},
            },
            headers={"Authorization": f"Bearer {settings.paystack_secret_key}"},
        )
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("paystack_initialize_failed", error=repr(exc))
        raise HTTPException(status_code=502, detail="Payment provider request failed.") from exc
    url = (data.get("data") or {}).get("authorization_url") if isinstance(data, dict) else None
    if not url:
        raise HTTPException(status_code=502, detail="Payment provider request failed.")
    return str(url)


def paystack_verify(reference: str, *, client: httpx.Client | None = None) -> dict[str, Any]:
    """Fetch the authoritative transaction state from Paystack."""
    http = _http_client(client)
    try:
        response = http.get(
            f"{settings.paystack_base_url}/transaction/verify/{reference}",
            headers={"Authorization": f"Bearer {settings.paystack_secret_key}"},
        )
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("paystack_verify_failed", error=repr(exc))
        raise HTTPException(status_code=502, detail="Payment provider request failed.") from exc
    result = data.get("data") if isinstance(data, dict) else None
    if not isinstance(result, dict):
        raise HTTPException(status_code=502, detail="Payment provider request failed.")
    return result


def verify_paystack_signature(raw_body: bytes, signature: str | None) -> bool:
    """x-paystack-signature is HMAC-SHA512 of the raw body, keyed by the secret."""
    if not signature or not settings.paystack_secret_key:
        return False
    expected = hmac.new(
        settings.paystack_secret_key.encode("utf-8"), raw_body, hashlib.sha512
    ).hexdigest()
    return hmac.compare_digest(expected, signature)


def check_amount(record: PaymentTransactionRecord, data: dict[str, Any]) -> bool:
    """Provider-reported amount/currency must match the plan price exactly."""
    amount = data.get("amount")
    if amount is None:
        return False
    try:
        return (
            int(amount) == record.amount_minor
            and str(data.get("currency")) == record.currency
            and str(data.get("reference")) == record.reference
        )
    except (TypeError, ValueError):
        return False


# ---------------------------------------------------------------------------
# Paddle adapter (ACTIVE provider)
# ---------------------------------------------------------------------------

# Timestamp tolerance for webhook signatures. Paddle's own SDKs use
# five seconds, but that assumes the receiver is already running: on
# a cold-starting host (free-tier spin-down) a legitimately signed
# delivery can reach the verifier well over five seconds after
# signing, and rejecting it strands a paying customer until a retry
# happens to land warm. Five minutes is the common webhook practice
# (Stripe's default); the HMAC itself is the real authentication and
# fulfilment is idempotent, so a replay inside the window is a no-op.
PADDLE_SIGNATURE_TOLERANCE_SECONDS = 300


class PaddleRetryableError(Exception):
    """A Paddle fulfilment failure that a provider retry can fix.

    Raised for transient causes (the Paddle API fallback lookup
    failing, a tier write that did not land). The webhook route turns
    it into a 503 so Paddle redelivers; permanent rejects (unknown
    price, amount mismatch, unknown account) stay plain ``None``
    returns and are ACKed, because retrying them changes nothing.
    """


def paddle_price_id_for_plan(plan: str) -> str:
    """The configured Paddle price id for a purchasable plan."""
    plan_info(plan)  # 400 for unknown / non-purchasable plans
    return settings.paddle_price_starter if plan == "starter" else settings.paddle_price_pro


def paddle_plan_for_price_id(price_id: str) -> str | None:
    """Plan for a Paddle price id, or None when it is not one of ours.

    The price id is the fulfilment key: Paddle prices are immutable
    catalog objects, so a configured price id *is* a specific plan at
    a specific amount — an unknown price id can never upgrade anyone.
    """
    if price_id and price_id == settings.paddle_price_starter:
        return "starter"
    if price_id and price_id == settings.paddle_price_pro:
        return "pro"
    return None


def verify_paddle_signature(raw_body: bytes, header: str | None, *, now: int | None = None) -> bool:
    """Verify a ``Paddle-Signature`` header against the RAW body.

    Header shape: ``ts=<unix seconds>;h1=<hex HMAC-SHA256>`` where the
    signed payload is ``"{ts}:{raw body}"``, keyed with the
    notification destination secret. During secret rotation Paddle
    sends several ``h1`` values; any one match verifies. Timestamps
    outside the tolerance (see PADDLE_SIGNATURE_TOLERANCE_SECONDS)
    are rejected as replays.
    """
    if not header or not settings.paddle_notification_secret:
        return False
    ts: str | None = None
    signatures: list[str] = []
    for part in header.split(";"):
        key, sep, value = part.strip().partition("=")
        if not sep:
            continue
        if key == "ts":
            ts = value
        elif key == "h1":
            signatures.append(value)
    if ts is None or not signatures:
        return False
    try:
        ts_int = int(ts)
    except ValueError:
        return False
    current = int(time.time()) if now is None else now
    if abs(current - ts_int) > PADDLE_SIGNATURE_TOLERANCE_SECONDS:
        return False
    signed = ts.encode("utf-8") + b":" + raw_body
    expected = hmac.new(
        settings.paddle_notification_secret.encode("utf-8"), signed, hashlib.sha256
    ).hexdigest()
    return any(hmac.compare_digest(expected, candidate) for candidate in signatures)


def _paddle_items(data: dict[str, Any]) -> list[dict[str, Any]]:
    items = data.get("items")
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict)]


def paddle_plan_from_items(data: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    """(plan, item) for the first item priced by a configured price id."""
    for item in _paddle_items(data):
        price = item.get("price")
        price_id = str(price.get("id") or "") if isinstance(price, dict) else ""
        plan = paddle_plan_for_price_id(price_id)
        if plan is not None:
            return plan, item
    return None, None


def paddle_check_item_price(plan: str, item: dict[str, Any]) -> bool:
    """The unit price Paddle reports for the item must match the plan.

    Paddle is merchant of record, so the transaction grand total is
    NOT compared — it may legitimately carry tax that Paddle handles.
    What must match is the catalog unit price of the item itself: a
    mis-priced or swapped price in the Paddle catalog never upgrades.
    A payload without unit-price data is accepted on the strength of
    the price id alone (a Paddle price id fixes its amount).
    """
    info = plan_info(plan)
    price = item.get("price")
    unit = price.get("unit_price") if isinstance(price, dict) else None
    if not isinstance(unit, dict) or unit.get("amount") is None:
        return True
    try:
        if int(unit["amount"]) != info.amount_minor:
            return False
    except (TypeError, ValueError):
        return False
    currency = unit.get("currency_code")
    return currency is None or str(currency) == info.currency


def paddle_get_subscription(
    subscription_id: str, *, client: httpx.Client | None = None
) -> dict[str, Any]:
    """Fetch a subscription from the Paddle API.

    Webhook fallback: subscription events normally carry the account
    id in ``custom_data`` (copied from checkout); when one does not,
    the authoritative entity is fetched rather than guessed at.
    """
    http = _http_client(client)
    try:
        response = http.get(
            f"{settings.paddle_base_url}/subscriptions/{subscription_id}",
            headers={"Authorization": f"Bearer {settings.paddle_api_key}"},
        )
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("paddle_get_subscription_failed", error=repr(exc))
        raise HTTPException(status_code=502, detail="Payment provider request failed.") from exc
    result = data.get("data") if isinstance(data, dict) else None
    if not isinstance(result, dict):
        raise HTTPException(status_code=502, detail="Payment provider request failed.")
    return result


def _paddle_user_id(request: Request, data: dict[str, Any]) -> str | None:
    """Resolve the AetherMind account id for a Paddle entity payload."""
    custom = data.get("custom_data")
    if isinstance(custom, dict) and custom.get("user_id"):
        return str(custom["user_id"])
    entity_id = str(data.get("id") or "")
    subscription_id = (
        entity_id if entity_id.startswith("sub_") else str(data.get("subscription_id") or "")
    )
    if subscription_id.startswith("sub_") and settings.paddle_api_key:
        try:
            fetched = paddle_get_subscription(subscription_id)
        except HTTPException as exc:
            # Transient (Paddle API blip / network): the webhook must
            # NOT ack this — a retry can resolve the account, while a
            # 200 would strand a paying customer on the free tier.
            raise PaddleRetryableError("paddle subscription lookup failed") from exc
        fetched_custom = fetched.get("custom_data")
        if isinstance(fetched_custom, dict) and fetched_custom.get("user_id"):
            return str(fetched_custom["user_id"])
    return None


# ---------------------------------------------------------------------------
# Paddle subscription tracking (audit R2)
# ---------------------------------------------------------------------------
#
# Webhooks no longer write the account tier directly. Every Paddle
# subscription/transaction event first upserts the durable per-user
# subscription row (persistence.SubscriptionRecord), and the tier is
# then DERIVED from the user's current row. That gives lifecycle
# events the three anchors they previously lacked:
#
# - identity: events for a replaced subscription cannot move the
#   tier — derivation reads only the current row (newest applied
#   event), so a late ``canceled`` for an old subscription does not
#   downgrade a customer who re-subscribed;
# - ordering: a per-row ``last_event_at`` (the newest applied
#   ``occurred_at``) makes stale redeliveries no-ops — an upgrade
#   redelivered after a cancellation no longer resurrects the tier;
# - period: the current period end is the tier's backstop expiry, so
#   a paid tier cannot persist indefinitely if every cancellation /
#   past-due webhook is lost past Paddle's retry window.

# Paddle's status vocabulary -> the local one (records, read paths).
_PADDLE_STATUS_MAP = {
    "active": "active",
    "trialing": "trialing",
    "past_due": "past_due",
    "canceled": "cancelled",
    "paused": "paused",
}


def _paddle_status(raw: str) -> str:
    return _PADDLE_STATUS_MAP.get(raw, raw)


def _parse_event_ts(value: str) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _is_stale_event(existing_last_event_at: str, occurred_at: str) -> bool:
    """True when ``occurred_at`` is strictly older than the last applied event.

    Equal timestamps are NOT stale: a redelivery of the newest event
    must re-apply cleanly (it is how idempotent replays converge).
    Missing timestamps never block an event — ordering protection is
    only as strong as the data Paddle sent.
    """
    if not occurred_at or not existing_last_event_at:
        return False
    new_ts = _parse_event_ts(occurred_at)
    old_ts = _parse_event_ts(existing_last_event_at)
    if new_ts is not None and old_ts is not None:
        return new_ts < old_ts
    return occurred_at < existing_last_event_at


def _paddle_period(data: dict[str, Any]) -> tuple[str | None, str | None]:
    """(period start, period end) from a subscription or transaction payload."""
    for key in ("current_billing_period", "billing_period"):
        period = data.get(key)
        if isinstance(period, dict):
            start = period.get("starts_at")
            end = period.get("ends_at")
            return (str(start) if start else None, str(end) if end else None)
    return None, None


def _paddle_price_and_product(
    data: dict[str, Any],
) -> tuple[str, str | None, dict[str, Any] | None]:
    """(price_id, product_id, item) for the item that prices the plan.

    Prefers the item carrying a configured price id (the plan item);
    falls back to the first priced item so the row still records
    what Paddle says the subscription is billed on.
    """
    _plan, item = paddle_plan_from_items(data)
    if item is None:
        for candidate in _paddle_items(data):
            if isinstance(candidate.get("price"), dict):
                item = candidate
                break
    if item is None:
        return "", None, None
    price = item.get("price")
    if not isinstance(price, dict):
        return "", None, item
    product_id = price.get("product_id")
    return str(price.get("id") or ""), (str(product_id) if product_id else None), item


def _record_paddle_subscription(
    store: Any,
    *,
    user_id: str,
    data: dict[str, Any],
    occurred_at: str,
    status_override: str | None = None,
) -> tuple[SubscriptionRecord | None, bool]:
    """Upsert the tracked subscription row for a Paddle payload.

    Returns ``(record, applied)``. ``applied`` is False — and the
    stored row is left untouched — when the payload carries no
    subscription id, when the row belongs to a different account, or
    when the event is stale for this subscription. Fields the payload
    does not mention keep their stored values, so partial events
    (e.g. a cancellation with no period data) never blank the row.
    This function never writes the tier; see
    :func:`_sync_tier_from_subscription`.
    """
    entity_id = str(data.get("id") or "")
    subscription_id = (
        entity_id if entity_id.startswith("sub_") else str(data.get("subscription_id") or "")
    )
    if not subscription_id.startswith("sub_"):
        return None, False
    existing = store.get_subscription(subscription_id)
    if existing is not None:
        if existing.user_id != user_id:
            log.warning(
                "paddle_subscription_user_mismatch",
                subscription_id=subscription_id,
                stored_user_id=existing.user_id,
                event_user_id=user_id,
            )
            return None, False
        if _is_stale_event(existing.last_event_at, occurred_at):
            log.info(
                "paddle_subscription_stale_event_ignored",
                subscription_id=subscription_id,
                occurred_at=occurred_at,
                last_event_at=existing.last_event_at,
            )
            return existing, False
    price_id, product_id, _item = _paddle_price_and_product(data)
    plan = paddle_plan_for_price_id(price_id) or (existing.plan if existing else "")
    if status_override is not None:
        raw_status = status_override
    else:
        raw_status = _paddle_status(str(data.get("status") or ""))
    status = raw_status or (existing.status if existing else "")
    period_start, period_end = _paddle_period(data)
    scheduled = data.get("scheduled_change")
    if isinstance(scheduled, dict) and scheduled.get("action"):
        cancel_at_period_end = scheduled.get("action") == "cancel"
    elif scheduled is None and status in ("active", "trialing"):
        # No scheduled change on a live subscription: a previously
        # scheduled cancellation has been withdrawn (or never set).
        cancel_at_period_end = False
    else:
        cancel_at_period_end = existing.cancel_at_period_end if existing else False
    now = _now()
    record = SubscriptionRecord(
        subscription_id=subscription_id,
        user_id=user_id,
        customer_id=str(data.get("customer_id") or (existing.customer_id if existing else "")),
        price_id=price_id or (existing.price_id if existing else ""),
        product_id=product_id or (existing.product_id if existing else None),
        plan=plan,
        status=status,
        current_period_start=period_start or (existing.current_period_start if existing else None),
        current_period_end=period_end or (existing.current_period_end if existing else None),
        cancel_at_period_end=cancel_at_period_end,
        last_event_at=occurred_at or (existing.last_event_at if existing else ""),
        created_at=existing.created_at if existing else now,
        updated_at=now,
    )
    store.save_subscription(record)
    log.info(
        "paddle_subscription_recorded",
        subscription_id=subscription_id,
        user_id=user_id,
        status=status,
        plan=plan,
    )
    return record, True


def subscription_tier_for(record: SubscriptionRecord, *, now: datetime | None = None) -> str | None:
    """The tier a tracked subscription row implies, or None for no effect.

    ``active``/``trialing`` → the row's plan; ``past_due``/``paused``/
    ``cancelled`` → ``trial`` (the pre-R2 rules, unchanged: past-due
    downgrades immediately and recovery re-upgrades on the next
    successful payment event). Period-end backstop: an active row
    whose paid period has already ended implies ``trial`` even if
    its status never caught up — renewal events keep the period end
    in the future, so a live subscription is never cut by this.
    """
    if record.status in ("active", "trialing"):
        if not record.plan:
            return None
        current = now or datetime.now(UTC)
        period_end = _parse_event_ts(record.current_period_end or "")
        if period_end is not None and period_end <= current:
            return "trial"
        return record.plan
    if record.status in ("past_due", "paused", "cancelled"):
        return "trial"
    return None


def _sync_tier_from_subscription(store: Any, user_id: str) -> str | None:
    """Derive the user's tier from their current subscription row and write it.

    Returns the derived tier, or None when there is no row or the
    current row has no tier effect. A row for a vanished account is
    logged, never raised — webhook ACK semantics depend on it.
    """
    record = store.get_current_subscription(user_id)
    if record is None:
        return None
    tier = subscription_tier_for(record)
    if tier is None:
        return None
    user = store.get_user_by_id(user_id)
    if user is None:
        log.warning("paddle_subscription_unknown_user", user_id=user_id)
        return None
    if user.tier != tier:
        if not store.update_user_tier(user_id, tier):
            log.warning("paddle_subscription_unknown_user", user_id=user_id)
            return None
        log.info(
            "paddle_subscription_tier_set",
            user_id=user_id,
            tier=tier,
            subscription_id=record.subscription_id,
            status=record.status,
        )
    return tier


def current_subscription(request: Request, user_id: str) -> SubscriptionRecord | None:
    """The subscription row the user's tier is derived from (read paths)."""
    return auth.get_user_store(request).get_current_subscription(user_id)


def expire_lapsed_subscription(
    request: Request, user: auth.UserRecord
) -> SubscriptionRecord | None:
    """Read-path backstop for a lost cancellation webhook (audit R2c).

    When the current row says the subscription was cancelled
    effective at period end and that period has already ended, the
    paid tier should have ended with it: if the ``subscription.
    canceled`` delivery was lost, drop the tier to trial here rather
    than letting it persist indefinitely. Returns the current row
    either way (None when the user has no tracked subscription).
    Narrow by design: it fires only for the unambiguous
    cancel-at-period-end case, never for a merely stale period on a
    subscription that is still renewing.
    """
    store = auth.get_user_store(request)
    record = store.get_current_subscription(user.id)
    if record is None:
        return None
    period_end = _parse_event_ts(record.current_period_end or "")
    lapsed = (
        record.status in ("active", "trialing")
        and record.cancel_at_period_end
        and bool(record.plan)
        and user.tier == record.plan
        and period_end is not None
        and period_end <= datetime.now(UTC)
    )
    if lapsed and store.update_user_tier(user.id, "trial"):
        log.info(
            "paddle_subscription_lapsed_expired",
            user_id=user.id,
            subscription_id=record.subscription_id,
            period_end=record.current_period_end,
        )
    return record


def fulfil_paddle_transaction(
    request: Request, data: dict[str, Any], *, occurred_at: str = ""
) -> PaymentTransactionRecord | None:
    """``transaction.completed``: record the payment and upgrade.

    Idempotent by Paddle transaction id (it is the local reference):
    a replayed delivery finds the paid row and changes nothing. The
    plan comes only from a configured price id and the item's unit
    price must match the published plan price — anything else is
    logged and ignored, never upgraded.
    """
    transaction_id = str(data.get("id") or "")
    user_id = _paddle_user_id(request, data)
    plan, item = paddle_plan_from_items(data)
    if not transaction_id or user_id is None or plan is None or item is None:
        log.warning(
            "paddle_transaction_unmatched",
            transaction_id=transaction_id,
            has_user=bool(user_id),
            plan=plan,
        )
        return None
    if not paddle_check_item_price(plan, item):
        log.error("paddle_amount_mismatch", transaction_id=transaction_id, plan=plan)
        return None
    store = auth.get_user_store(request)
    if store.get_payment_transaction(transaction_id) is None:
        info = plan_info(plan)
        price = item.get("price")
        unit = price.get("unit_price") if isinstance(price, dict) else None
        amount, currency = info.amount_minor, info.currency
        if isinstance(unit, dict):
            raw_amount = unit.get("amount")
            if isinstance(raw_amount, (str, int)) and str(raw_amount).isdigit():
                amount = int(raw_amount)
            if unit.get("currency_code"):
                currency = str(unit["currency_code"])
        store.save_payment_transaction(
            PaymentTransactionRecord(
                reference=transaction_id,
                user_id=user_id,
                provider="paddle",
                plan=plan,
                amount_minor=amount,
                currency=currency,
                status="initialized",
                created_at=_now(),
                paid_at=None,
            )
        )
    result = fulfil_paid_transaction(request, transaction_id)
    # Track the subscription behind the payment (audit R2): the
    # transaction's billing period refreshes the row, and a completed
    # payment means the subscription is active — including recovery
    # from past_due, which re-upgrades through the same derivation.
    _record_paddle_subscription(
        store, user_id=user_id, data=data, occurred_at=occurred_at, status_override="active"
    )
    _sync_tier_from_subscription(store, user_id)
    return result


def apply_paddle_subscription(
    request: Request, data: dict[str, Any], *, occurred_at: str = ""
) -> str | None:
    """Apply a subscription event: upsert the tracked row, derive the tier.

    The event's state lands on the per-user subscription record
    first (audit R2); the tier is then derived from the user's
    current row by :func:`_sync_tier_from_subscription` —
    ``active``/``trialing`` → the plan of the subscription's price;
    ``cancelled``/``past_due``/``paused`` → back to ``trial``: the
    quota system's trial window is anchored at registration, so an
    account whose trial elapsed is immediately ``trial_expired`` —
    the same end state as never having paid. (``paused`` fires when
    a pause takes effect, i.e. after the paid period ends, so no
    paid time is cut short.)

    Guards, in order: an activation whose price is unknown or whose
    unit price does not match the plan is refused outright (nothing
    is recorded — a mis-priced catalog item must not upgrade, or
    anchor state, via the subscription path); an event that is stale
    for its subscription, or that belongs to a replaced
    subscription, is recorded at most on its own row and never moves
    the tier. Returns the tier derived, or None when the event had
    no tier effect.
    """
    user_id = _paddle_user_id(request, data)
    if user_id is None:
        log.warning("paddle_subscription_no_user", subscription_id=data.get("id"))
        return None
    store = auth.get_user_store(request)
    status = _paddle_status(str(data.get("status") or ""))
    if status in ("active", "trialing"):
        plan, item = paddle_plan_from_items(data)
        if plan is None or item is None:
            log.warning("paddle_subscription_unknown_price", subscription_id=data.get("id"))
            return None
        if not paddle_check_item_price(plan, item):
            # Same guard as the transaction path: a mis-priced catalog
            # item must not upgrade via subscription events either.
            log.error(
                "paddle_subscription_amount_mismatch",
                subscription_id=data.get("id"),
                plan=plan,
            )
            return None
    _record, applied = _record_paddle_subscription(
        store, user_id=user_id, data=data, occurred_at=occurred_at
    )
    if not applied:
        return None
    return _sync_tier_from_subscription(store, user_id)


# ---------------------------------------------------------------------------
# Google Pay via Stripe (processor boundary)
# ---------------------------------------------------------------------------


def stripe_charge_google_pay_token(
    *,
    token_id: str,
    record: PaymentTransactionRecord,
    client: httpx.Client | None = None,
) -> bool:
    """Charge a Google Pay (Stripe) token via a PaymentIntent.

    The token from Google Pay's Stripe gateway tokenisation is a
    Stripe token (``tok_...``): create a PaymentMethod from it, then a
    confirmed PaymentIntent for the plan amount. Returns True only
    when Stripe reports the intent ``succeeded``.
    """
    http = _http_client(client)
    headers = {"Authorization": f"Bearer {settings.stripe_secret_key}"}
    try:
        method = http.post(
            f"{settings.stripe_base_url}/v1/payment_methods",
            data={"type": "card", "card[token]": token_id},
            headers=headers,
        )
        method.raise_for_status()
        method_id = method.json()["id"]
        intent = http.post(
            f"{settings.stripe_base_url}/v1/payment_intents",
            data={
                "amount": record.amount_minor,
                "currency": record.currency.lower(),
                "payment_method": method_id,
                "confirm": "true",
                "description": f"AetherMind {record.plan} plan (Google Pay)",
                "metadata[reference]": record.reference,
            },
            # A retry of THIS charge (same server-side transaction)
            # replays safely instead of double-charging; the reference
            # is unique per transaction record.
            headers={**headers, "Idempotency-Key": record.reference},
        )
        intent.raise_for_status()
        return str(intent.json().get("status")) == "succeeded"
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        log.warning("stripe_google_pay_charge_failed", error=repr(exc))
        return False


__all__ = [
    "PLANS",
    "PADDLE_SIGNATURE_TOLERANCE_SECONDS",
    "PaddleRetryableError",
    "PlanInfo",
    "apply_paddle_subscription",
    "check_amount",
    "create_transaction",
    "current_subscription",
    "expire_lapsed_subscription",
    "fulfil_paid_transaction",
    "fulfil_paddle_transaction",
    "mark_failed",
    "new_reference",
    "paddle_check_item_price",
    "paddle_get_subscription",
    "paddle_plan_for_price_id",
    "paddle_plan_from_items",
    "paddle_price_id_for_plan",
    "paystack_initialize",
    "paystack_verify",
    "plan_info",
    "stripe_charge_google_pay_token",
    "subscription_tier_for",
    "verify_paddle_signature",
    "verify_paystack_signature",
]
