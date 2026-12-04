"""Billing: plan upgrades via Paystack, and Google Pay via Stripe.

Provider-agnostic shape, following the pattern Samuel's Skyline Air
Phase 6 established: an adapter per provider behind env-gated config,
server-side amount verification, HMAC-verified webhooks, and
idempotent fulfilment. With no provider configured, the billing
endpoints report "not configured" — there is no dormant charge path.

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
    store.update_user_tier(record.user_id, record.plan)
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
    try:
        return (
            int(data.get("amount")) == record.amount_minor
            and str(data.get("currency")) == record.currency
            and str(data.get("reference")) == record.reference
        )
    except (TypeError, ValueError):
        return False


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
            headers=headers,
        )
        intent.raise_for_status()
        return str(intent.json().get("status")) == "succeeded"
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        log.warning("stripe_google_pay_charge_failed", error=repr(exc))
        return False


__all__ = [
    "PLANS",
    "PlanInfo",
    "check_amount",
    "create_transaction",
    "fulfil_paid_transaction",
    "mark_failed",
    "new_reference",
    "paystack_initialize",
    "paystack_verify",
    "plan_info",
    "stripe_charge_google_pay_token",
    "verify_paystack_signature",
]
