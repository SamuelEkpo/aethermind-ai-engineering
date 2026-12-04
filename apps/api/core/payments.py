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
from apps.api.core.persistence import PaymentTransactionRecord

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


def fulfil_paddle_transaction(
    request: Request, data: dict[str, Any]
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
    return fulfil_paid_transaction(request, transaction_id)


def apply_paddle_subscription(request: Request, data: dict[str, Any]) -> str | None:
    """Apply a subscription state change to the account tier.

    ``active``/``trialing`` → the plan of the subscription's price.
    ``canceled``/``past_due``/``paused`` → back to ``trial``: the
    quota system's trial window is anchored at registration, so an
    account whose trial elapsed is immediately ``trial_expired`` —
    the same end state as never having paid. (``paused`` fires when
    a pause takes effect, i.e. after the paid period ends, so no
    paid time is cut short.) Tier writes are naturally idempotent,
    so duplicate deliveries are no-ops. Returns the tier applied, or
    None when nothing changed (unknown price, unknown account, or a
    status with no tier effect).
    """
    user_id = _paddle_user_id(request, data)
    if user_id is None:
        log.warning("paddle_subscription_no_user", subscription_id=data.get("id"))
        return None
    store = auth.get_user_store(request)
    status = str(data.get("status") or "")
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
        if not store.update_user_tier(user_id, plan):
            log.warning("paddle_subscription_unknown_user", user_id=user_id)
            return None
        log.info("paddle_subscription_tier_set", user_id=user_id, plan=plan)
        return plan
    if status in ("canceled", "past_due", "paused"):
        if not store.update_user_tier(user_id, "trial"):
            log.warning("paddle_subscription_unknown_user", user_id=user_id)
            return None
        log.info("paddle_subscription_downgraded", user_id=user_id, status=status)
        return "trial"
    log.info("paddle_subscription_status_ignored", status=status)
    return None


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
    "verify_paddle_signature",
    "verify_paystack_signature",
]
