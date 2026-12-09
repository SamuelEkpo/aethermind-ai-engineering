"""Billing endpoints (under /v1/auth/billing).

Account operations authenticated by the customer's JWT, like the
rest of /v1/auth/*. The provider-facing exceptions are authenticated
by the provider instead: the Paddle and Paystack **webhooks** by
their HMAC signatures, and the Paystack **callback** by server-side
verification with the secret key — a browser redirect cannot carry
our JWT, and neither path trusts anything the browser claims.

**Billing is CLOSED** (Samuel, 2026-12-09): payments stay down
until AetherMind has an audience. ``settings.billing_open`` defaults
to False; while closed, every checkout endpoint (Paddle, Paystack,
Google Pay) refuses with 503 ``billing_not_open`` before touching a
provider, and the plans response reports nothing purchasable and
hands out no provider checkout configuration. All provider code —
Paddle (the designated provider since Samuel's 2026-12-04 switch),
the dormant Paystack legacy, Google Pay, the webhooks and the
subscription tracking — stays in the codebase, inert, ready to be
switched on by opening the flag; reads (plans, history, existing
subscription state) keep working exactly as before.

Behaviour when unconfigured is honest, following the Skyline
pattern: with no provider configured the checkout endpoints return
503 ``payments_not_configured`` and no charge path exists; Google
Pay reports its processor state in the plans response and its
charge endpoint 503s until a processor is configured.
"""

from __future__ import annotations

import json

import structlog
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from apps.api.core import auth, payments
from apps.api.core.config import settings

router = APIRouter(prefix="/v1/auth/billing", tags=["billing"])
log = structlog.get_logger(__name__)


class PlanEntry(BaseModel):
    plan: str
    amount_minor: int
    currency: str
    purchasable: bool


class GooglePayInfo(BaseModel):
    available: bool
    environment: str
    merchant_name: str
    processor: str | None = None
    gateway_merchant_id: str | None = None  # Stripe publishable key, for tokenisation


class PaddleInfo(BaseModel):
    environment: str  # sandbox | production
    client_token: str  # client-side token — designed to be public (Paddle.js)
    price_starter: str
    price_pro: str


class SubscriptionInfo(BaseModel):
    """The caller's tracked Paddle subscription (audit R2).

    Mirrors the durable subscription row the tier is derived from;
    null when the account has never had a tracked subscription.
    ``status`` uses the local vocabulary: active, trialing, past_due,
    cancelled, paused.
    """

    subscription_id: str
    customer_id: str
    plan: str  # starter | pro | "" (price not one of ours)
    status: str
    price_id: str
    product_id: str | None = None
    current_period_start: str | None = None
    current_period_end: str | None = None
    cancel_at_period_end: bool = False
    updated_at: str


class PlansResponse(BaseModel):
    plans: list[PlanEntry]
    billing_open: bool = False  # master switch; False = nothing purchasable
    provider: str | None = None  # active provider: "paddle" | "paystack" | None
    paddle_configured: bool = False
    paddle: PaddleInfo | None = None
    paystack_configured: bool
    google_pay_via_paystack: bool  # channel enabled → offered inside Paystack checkout
    google_pay: GooglePayInfo
    subscription: SubscriptionInfo | None = None


class CheckoutRequest(BaseModel):
    plan: str = Field(..., max_length=16)


class CheckoutResponse(BaseModel):
    authorization_url: str
    reference: str


class GooglePayChargeRequest(BaseModel):
    plan: str = Field(..., max_length=16)
    payment_token: str = Field(..., min_length=4, max_length=512)


class TransactionEntry(BaseModel):
    reference: str
    provider: str
    plan: str
    amount_minor: int
    currency: str
    status: str
    created_at: str
    paid_at: str | None = None


class HistoryResponse(BaseModel):
    transactions: list[TransactionEntry]
    subscription: SubscriptionInfo | None = None


def subscription_info_for(request: Request, user: auth.UserRecord) -> SubscriptionInfo | None:
    """The caller's current subscription state for read responses.

    Runs the read-path backstop first (a lapsed cancel-at-period-end
    subscription whose cancellation webhook was lost expires here),
    then mirrors the tracked row. Shared with /v1/auth/me.
    """
    record = payments.expire_lapsed_subscription(request, user)
    if record is None:
        return None
    return SubscriptionInfo(
        subscription_id=record.subscription_id,
        customer_id=record.customer_id,
        plan=record.plan,
        status=record.status,
        price_id=record.price_id,
        product_id=record.product_id,
        current_period_start=record.current_period_start,
        current_period_end=record.current_period_end,
        cancel_at_period_end=record.cancel_at_period_end,
        updated_at=record.updated_at,
    )


def _google_pay_info() -> GooglePayInfo:
    return GooglePayInfo(
        available=settings.google_pay_available,
        environment=settings.google_pay_environment,
        merchant_name=settings.google_pay_merchant_name,
        processor=settings.google_pay_processor or None,
        gateway_merchant_id=(
            settings.stripe_publishable_key if settings.google_pay_processor == "stripe" else None
        ),
    )


def _require_billing_open() -> None:
    """The billing master switch: while closed, no checkout of any
    provider may initialise — the refusal is the same honest shape
    as the other billing errors (503 + machine-readable code)."""
    if not settings.billing_open:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "billing_not_open",
                "message": (
                    "Billing is not open yet — AetherMind is free to use "
                    "during this early-access period, and paid plans open "
                    "later. No charge has been made."
                ),
            },
        )


@router.get("/plans", response_model=PlansResponse)
def plans(request: Request) -> PlansResponse:
    user = auth.get_current_user(request)
    entries = [
        PlanEntry(
            plan=name,
            amount_minor=amount,
            currency=currency,
            purchasable=settings.billing_open,
        )
        for name, (amount, currency) in payments.PLANS.items()
    ]
    entries.append(PlanEntry(plan="custom", amount_minor=0, currency="USD", purchasable=False))
    paddle_info = None
    if settings.billing_open and settings.paddle_configured:
        paddle_info = PaddleInfo(
            environment=settings.paddle_environment,
            client_token=settings.paddle_client_token,
            price_starter=settings.paddle_price_starter,
            price_pro=settings.paddle_price_pro,
        )
    google_pay_info = _google_pay_info()
    if not settings.billing_open:
        google_pay_info.available = False
    return PlansResponse(
        plans=entries,
        billing_open=settings.billing_open,
        provider=settings.active_payment_provider,
        paddle_configured=settings.billing_open and settings.paddle_configured,
        paddle=paddle_info,
        paystack_configured=settings.billing_open and settings.paystack_configured,
        google_pay_via_paystack=(
            settings.billing_open
            and settings.paystack_configured
            and settings.paystack_google_pay_channel
        ),
        google_pay=google_pay_info,
        subscription=subscription_info_for(request, user),
    )


_TIER_RANK = {"trial": 0, "starter": 1, "pro": 2, "custom": 3, "admin": 4}


def _guard_not_a_downgrade(user: auth.UserRecord, plan: str) -> None:
    """Refuse a purchase that cannot improve the account's plan.

    Without this, a Pro customer could pay for Starter (an instant,
    paid downgrade via the next webhook) or subscribe twice in
    parallel — and one later cancellation would then kill the tier
    while the other subscription is still paid. Plan changes that
    are not upgrades go through support until subscription
    management exists.
    """
    if _TIER_RANK.get(user.tier, 0) >= _TIER_RANK[plan]:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "plan_not_an_upgrade",
                "message": (
                    f"Your current plan ({user.tier}) already covers the "
                    f"{plan} plan, so a new {plan} subscription would not "
                    "change your access. Contact support to change plans."
                ),
            },
        )


# Tracked-subscription states that still represent a live (or
# recoverable) subscription for purchase-guard purposes. A cancelled
# row is deliberately absent: re-subscribing after cancellation is
# the legitimate path back.
_LIVE_SUBSCRIPTION_STATUSES = ("active", "trialing", "past_due", "paused")


def _guard_against_tracked_subscription(request: Request, user: auth.UserRecord, plan: str) -> None:
    """The record-based half of the purchase guard (audit R2).

    The tier check above can drift from the durable truth (a tier
    write that never landed, a manual tier edit); the tracked
    subscription row cannot. A live row whose plan already covers
    the requested plan refuses the purchase with the same error —
    including the duplicate-subscription case the tier alone would
    miss after such a drift.
    """
    record = auth.get_user_store(request).get_current_subscription(user.id)
    if record is None or record.status not in _LIVE_SUBSCRIPTION_STATUSES or not record.plan:
        return
    if _TIER_RANK.get(record.plan, 0) >= _TIER_RANK[plan]:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "plan_not_an_upgrade",
                "message": (
                    f"Your current plan ({record.plan}) already covers the "
                    f"{plan} plan, so a new {plan} subscription would not "
                    "change your access. Contact support to change plans."
                ),
            },
        )


@router.post("/checkout", response_model=CheckoutResponse)
def checkout(request: Request, body: CheckoutRequest) -> CheckoutResponse:
    """Legacy Paystack redirect checkout — dormant since the Paddle switch.

    When Paddle is configured it is the active provider and this
    endpoint refuses rather than starting a Paystack charge: new
    checkouts go through the Paddle.js overlay (``/paddle/checkout``).
    """
    user = auth.get_current_user(request)
    _require_billing_open()
    payments.plan_info(body.plan)  # 400 for unknown / non-purchasable plans
    _guard_not_a_downgrade(user, body.plan)
    _guard_against_tracked_subscription(request, user, body.plan)
    if settings.paddle_configured:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "provider_is_paddle",
                "message": (
                    "Paddle is the active payment provider on this deployment; "
                    "checkout opens in the dashboard via Paddle.js "
                    "(POST /v1/auth/billing/paddle/checkout)."
                ),
            },
        )
    if not settings.paystack_configured:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "payments_not_configured",
                "message": (
                    "Online payments are not configured on this deployment yet "
                    "(no payment provider key). See docs/payments-setup.md."
                ),
            },
        )
    record = payments.create_transaction(
        request, user_id=user.id, provider="paystack", plan=body.plan
    )
    try:
        url = payments.paystack_initialize(email=user.email, record=record)
    except HTTPException:
        payments.mark_failed(request, record.reference)
        raise
    return CheckoutResponse(authorization_url=url, reference=record.reference)


@router.get("/paystack/callback")
def paystack_callback(request: Request, reference: str = "") -> RedirectResponse:
    """Browser return from Paystack checkout: verify, fulfil, redirect.

    Nothing the browser says is trusted — the transaction state is
    fetched from Paystack with the secret key, and amount/currency
    must match the recorded plan price before any upgrade.
    """
    dashboard = f"{settings.site_public_base_url}/dashboard.html"
    if not reference or not settings.paystack_configured:
        return RedirectResponse(f"{dashboard}#payment=error", status_code=302)
    record = auth.get_user_store(request).get_payment_transaction(reference)
    if record is None:
        return RedirectResponse(f"{dashboard}#payment=error", status_code=302)
    try:
        data = payments.paystack_verify(reference)
    except HTTPException:
        return RedirectResponse(f"{dashboard}#payment=error", status_code=302)
    if data.get("status") == "success" and payments.check_amount(record, data):
        payments.fulfil_paid_transaction(request, reference)
        return RedirectResponse(f"{dashboard}#payment=success", status_code=302)
    if data.get("status") == "success":
        # Paid, but not for the recorded amount — never upgrade on a
        # mismatch; log it loudly for operator review (Skyline pattern).
        log.error("paystack_amount_mismatch", reference=reference)
    payments.mark_failed(request, reference)
    return RedirectResponse(f"{dashboard}#payment=failed", status_code=302)


@router.post("/paystack/webhook")
async def paystack_webhook(request: Request) -> dict[str, bool]:
    """Paystack webhook: HMAC-verified, idempotent fulfilment.

    Always 200s a well-signed event we recognise (including duplicates
    — Paystack retries non-200s), 401s a bad signature, and ignores
    event types we do not handle.
    """
    raw = await request.body()
    if not settings.paystack_configured:
        raise HTTPException(status_code=503, detail="Payments are not configured.")
    if not payments.verify_paystack_signature(raw, request.headers.get("x-paystack-signature")):
        log.warning("paystack_webhook_bad_signature")
        raise HTTPException(status_code=401, detail="Invalid signature.")
    import json as _json

    try:
        event = _json.loads(raw)
    except ValueError:
        raise HTTPException(status_code=400, detail="Malformed event.") from None
    if event.get("event") != "charge.success":
        return {"received": True}
    data = event.get("data") or {}
    reference = str(data.get("reference") or "")
    record = auth.get_user_store(request).get_payment_transaction(reference)
    if record is None:
        log.warning("paystack_webhook_unknown_reference", reference=reference)
        return {"received": True}
    if not payments.check_amount(record, data):
        log.error("paystack_webhook_amount_mismatch", reference=reference)
        return {"received": True}
    payments.fulfil_paid_transaction(request, reference)
    return {"received": True}


class PaddleCheckoutResponse(BaseModel):
    plan: str
    price_id: str
    environment: str
    client_token: str  # client-side token — designed to be public (Paddle.js)
    customer_email: str
    custom_data: dict[str, str]  # carries the account id into Paddle's webhooks


@router.post("/paddle/checkout", response_model=PaddleCheckoutResponse)
def paddle_checkout(request: Request, body: CheckoutRequest) -> PaddleCheckoutResponse:
    """Everything the dashboard needs to open the Paddle.js overlay.

    Paddle hosts the checkout and the subscription, so there is no
    server-side transaction to create here: the response carries the
    configured price id for the plan, the public client token, the
    environment, and the ``custom_data`` that ties the resulting
    subscription back to this account in webhooks.
    """
    user = auth.get_current_user(request)
    _require_billing_open()
    payments.plan_info(body.plan)  # 400 for unknown / non-purchasable plans
    _guard_not_a_downgrade(user, body.plan)
    _guard_against_tracked_subscription(request, user, body.plan)
    if not settings.paddle_configured:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "payments_not_configured",
                "message": (
                    "Online payments are not configured on this deployment yet "
                    "(Paddle is not set up). See docs/payments-setup.md."
                ),
            },
        )
    return PaddleCheckoutResponse(
        plan=body.plan,
        price_id=payments.paddle_price_id_for_plan(body.plan),
        environment=settings.paddle_environment,
        client_token=settings.paddle_client_token,
        customer_email=user.email,
        custom_data={"user_id": user.id},
    )


@router.post("/paddle/webhook")
async def paddle_webhook(request: Request) -> dict[str, bool]:
    """Paddle webhook: signature-verified on the raw body, idempotent.

    The signature is checked BEFORE the body is parsed (Paddle signs
    the exact bytes). Always 200s a well-signed event, including
    duplicates and event types we do not handle — Paddle retries
    non-200s. Subscription state drives the tier; a completed
    transaction records the payment and upgrades through the same
    idempotent fulfilment as every other provider.
    """
    raw = await request.body()
    if not settings.paddle_configured:
        raise HTTPException(status_code=503, detail="Payments are not configured.")
    if not payments.verify_paddle_signature(raw, request.headers.get("paddle-signature")):
        log.warning("paddle_webhook_bad_signature")
        raise HTTPException(status_code=401, detail="Invalid signature.")
    try:
        event = json.loads(raw)
    except ValueError:
        raise HTTPException(status_code=400, detail="Malformed event.") from None
    if not isinstance(event, dict):
        raise HTTPException(status_code=400, detail="Malformed event.")
    event_type = str(event.get("event_type") or "")
    # The envelope's occurred_at is the ordering anchor for the
    # tracked subscription row (audit R2): handlers ignore events
    # older than the newest one already applied.
    occurred_at = str(event.get("occurred_at") or "")
    data = event.get("data")
    if not isinstance(data, dict):
        return {"received": True}
    try:
        if event_type == "transaction.completed":
            payments.fulfil_paddle_transaction(request, data, occurred_at=occurred_at)
        elif event_type in (
            "subscription.created",
            "subscription.activated",
            "subscription.updated",
            "subscription.canceled",
            "subscription.past_due",
            "subscription.paused",
            "subscription.resumed",
        ):
            payments.apply_paddle_subscription(request, data, occurred_at=occurred_at)
        else:
            log.info("paddle_webhook_event_ignored", event_type=event_type)
    except payments.PaddleRetryableError:
        # Transient fulfilment failure: a 503 makes Paddle redeliver
        # (fulfilment is idempotent, so the retry is safe). ACKing
        # here would strand a paying customer with no reconciliation.
        log.warning("paddle_webhook_fulfilment_deferred", event_type=event_type)
        raise HTTPException(
            status_code=503, detail="Fulfilment temporarily unavailable; retry."
        ) from None
    return {"received": True}


@router.post("/googlepay/charge")
def googlepay_charge(request: Request, body: GooglePayChargeRequest) -> dict[str, str]:
    """Charge a Google Pay token through the configured processor.

    Exists only up to the processor boundary: with no processor
    configured this 503s honestly and no charge is attempted. With
    Stripe configured, the token is charged and fulfilment runs
    through the same idempotent path as Paystack.
    """
    user = auth.get_current_user(request)
    _require_billing_open()
    payments.plan_info(body.plan)
    _guard_not_a_downgrade(user, body.plan)
    if not settings.google_pay_available:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "google_pay_not_configured",
                "message": (
                    "Google Pay is not active on this deployment: it needs a "
                    "supporting processor (Stripe) configured by the operator. "
                    "See docs/payments-setup.md."
                ),
            },
        )
    record = payments.create_transaction(
        request, user_id=user.id, provider="googlepay_stripe", plan=body.plan
    )
    if payments.stripe_charge_google_pay_token(token_id=body.payment_token, record=record):
        payments.fulfil_paid_transaction(request, record.reference)
        return {"status": "paid", "reference": record.reference}
    payments.mark_failed(request, record.reference)
    raise HTTPException(status_code=502, detail="The Google Pay charge did not succeed.")


@router.get("/history", response_model=HistoryResponse)
def history(request: Request) -> HistoryResponse:
    user = auth.get_current_user(request)
    rows = auth.get_user_store(request).list_payment_transactions(user.id)
    return HistoryResponse(
        transactions=[
            TransactionEntry(
                reference=row.reference,
                provider=row.provider,
                plan=row.plan,
                amount_minor=row.amount_minor,
                currency=row.currency,
                status=row.status,
                created_at=row.created_at,
                paid_at=row.paid_at,
            )
            for row in rows
        ],
        subscription=subscription_info_for(request, user),
    )


__all__ = ["router"]
