# Payments setup — Paddle (active), Paystack (dormant), Google Pay, GitHub OAuth

Everything in this area that needs an operator account lives here.
**Golden rule: keys are entered by Samuel directly in the Render
dashboard environment — never pasted in chat, never committed.**

Current state (honest):

- **Paddle Billing is the active payment provider** (Samuel's
  decision, 2026-12-04, after the Paystack activation stalled). The
  checkout, webhook and subscription-lifecycle code is live but
  *inactive* until the Paddle env vars below are set. Without them,
  the checkout endpoint returns `503 payments_not_configured`, the
  plans endpoint reports `provider: null`, and the dashboard says
  upgrades are arranged with support. No charge path exists.
- **Paystack is dormant legacy.** Its code is kept (not deleted) and
  would only run if Paddle were unconfigured; when Paddle *is*
  configured it wins outright — the old Paystack checkout endpoint
  refuses with `provider_is_paddle` rather than starting a charge.
- **Google Pay**: inside Paddle's checkout, wallet payment methods
  (Apple Pay / Google Pay where Paddle offers them) are presented by
  Paddle itself — no separate setup. The standalone Google Pay
  button (Stripe processor) remains built and inactive; see §3.
- **Connect GitHub** is **live** (the OAuth app in §4 was created and
  its env vars are set; §4 remains the rebuild reference).

### How Paddle differs from Paystack (read once)

- **Merchant of record.** Paddle is the seller of record: it runs
  the checkout, collects and remits sales tax/VAT worldwide, issues
  invoices, and pays us out. There is no per-country tax setup.
- **Prices live in Paddle's catalog.** Starter/Pro are *price
  objects* in the Paddle dashboard; the app only holds their ids
  (`PADDLE_PRICE_STARTER`, `PADDLE_PRICE_PRO`). Checkout amounts are
  whatever the catalog price says — our server still verifies the
  reported unit price against the published $14/$45 before upgrading.
- **Subscriptions live in Paddle.** Renewals, dunning, cancellation
  and proration happen in Paddle; our tier simply follows Paddle's
  subscription state via webhooks (`active`/`trialing` → plan tier;
  `canceled`/`past_due` → back to trial semantics).
- **No redirect callback.** Checkout is the Paddle.js overlay inside
  the dashboard; the webhook is the only fulfilment path.

---

## 1. Paddle — account, catalog, keys (Samuel)

Do this in the **Sandbox** first (Paddle's sandbox is a separate
dashboard with test data — sign up at <https://www.paddle.com> and
use the sandbox environment to start).

1. **Create the products and prices.** In the Paddle dashboard →
   **Catalog → Products**, create:
   - Product **AetherMind Starter** with a recurring price of
     **$14.00 / month** (USD).
   - Product **AetherMind Pro** with a recurring price of
     **$45.00 / month** (USD).
   Copy each **price id** (`pri_…`) — they go into Render below.
2. **Create API credentials.** **Developer Tools → Authentication**:
   - Create an **API key** (server-side; keep it out of chat).
   - Create a **client-side token** (this one is public by design —
     the dashboard's Paddle.js uses it).
3. **Create the webhook destination.** **Developer Tools →
   Notifications → New destination**:
   - URL: `https://aethermind-api-5xm2.onrender.com/v1/auth/billing/paddle/webhook`
   - Subscribe to at least: `transaction.completed`,
     `subscription.created`, `subscription.activated`,
     `subscription.updated`, `subscription.canceled`,
     `subscription.past_due`.
   - Copy the destination's **secret key** (`pdl_ntfset_…`) — shown
     in the destination's details.
4. **Set the Render env.** In the **Render** dashboard →
   `aethermind-api` service → **Environment**, add (you paste the
   secret values there yourself):
   - `PADDLE_API_KEY` = the API key from step 2
   - `PADDLE_NOTIFICATION_SECRET` = the secret from step 3
   - `PADDLE_CLIENT_TOKEN` = the client-side token from step 2
   - `PADDLE_ENVIRONMENT` = `sandbox`
   - `PADDLE_PRICE_STARTER` = the Starter price id from step 1
   - `PADDLE_PRICE_PRO` = the Pro price id from step 1
5. Render redeploys on the env change (or trigger a manual deploy).

### Test run (end-to-end, sandbox)

1. Sign in at <https://aethermind-site.onrender.com/login.html>,
   open the dashboard → **Plan & billing**. The upgrade buttons are
   now live (before the env was added they showed the honest
   "not switched on" message).
2. Click **Upgrade to Starter — $14/mo**. The Paddle checkout opens
   as an overlay on the dashboard.
3. Pay with one of Paddle's published **sandbox test payment
   methods** (Paddle Developer docs → *Test payment methods*).
4. The dashboard shows "Payment received". Within moments the
   webhook lands: your plan pill shows **starter**, and **Payment
   history** shows the transaction as `paid` with provider `paddle`.
5. Cross-check in the Paddle sandbox dashboard: the transaction and
   subscription exist, and **Developer Tools → Notifications** shows
   the `transaction.completed` / `subscription.*` deliveries to our
   webhook returning 200.
6. Also test the lifecycle: cancel the subscription in the Paddle
   dashboard → our webhook downgrades the account back to trial
   semantics.

Failure modes already handled in code: wrong webhook signature →
401 and nothing applied; stale/replayed timestamp → 401 (Paddle's
own SDK tolerance, 5s); unknown price id → acknowledged but **never**
upgraded (logged); catalog unit price not matching the published
plan price → acknowledged but never upgraded (logged as an error);
duplicate delivery → idempotent no-op (same payment row, same
`paid_at`).

Subscription state is tracked per user (audit R2): every
`subscription.*` / `transaction.completed` event upserts a durable
row in `user_subscriptions` (subscription id, customer, price,
plan, status, current period, cancel-at-period-end flag, last
applied `occurred_at`) and the account tier is **derived** from the
current row. Consequences: an event older than the newest applied
event is ignored (a redelivered upgrade cannot resurrect a
cancelled plan); events for a replaced subscription never move the
tier (a late cancellation cannot downgrade a re-subscribed
customer); the current period end is a backstop expiry, and a
cancel-at-period-end subscription whose cancellation webhook was
lost is expired on the next account read. The current row is
exposed as `subscription` on `GET /v1/auth/me`,
`GET /v1/auth/billing/plans` and `GET /v1/auth/billing/history`,
and the checkout guard checks the row as well as the tier, so a
drifted tier cannot be used to buy a duplicate subscription.

### Going live later (the gate)

Paddle requires **business verification and domain approval** before
a production account can take real payments. When that is approved:
create the same products/prices, API key, client token and
notification destination in the **production** dashboard, then update
the six Render env vars (production values, `PADDLE_ENVIRONMENT` =
`production`) and redeploy. Nothing in code changes.

## 2. Paystack — DORMANT / legacy (kept, not active)

Samuel switched AetherMind to Paddle on 2026-12-04 after the
Paystack account activation stalled (email verification never
completed). The Paystack checkout/webhook/callback code remains in
the codebase untouched, but it is **not** the active provider: it
can only take a payment when Paddle is entirely unconfigured, and
the moment Paddle env is set, Paddle wins and the Paystack checkout
endpoint refuses. Do not set `PAYSTACK_SECRET_KEY` expecting live
payments. The historical activation steps (Paystack dashboard →
Settings → API Keys & Webhooks → test secret key → Render env →
webhook URL `…/v1/auth/billing/paystack/webhook`) are preserved in
git history if the provider is ever revived deliberately.

## 3. Google Pay

### Route A — inside Paddle checkout (automatic, no setup)

Paddle's hosted checkout presents the wallet payment methods Paddle
supports (including Apple Pay / Google Pay on eligible devices and
browsers) as part of the overlay. Nothing to configure on our side.

### Route B — standalone button on our own domain (optional, gated, dormant)

Only relevant outside the Paddle flow. What is built: the dashboard
button (Google Pay API, TEST environment, Stripe gateway
tokenisation) and the server charge endpoint
(`POST /v1/auth/billing/googlepay/charge`, Stripe PaymentIntent,
same idempotent fulfilment). What it still needs from Samuel:

1. A **Stripe** account; in Render set `STRIPE_SECRET_KEY`,
   `STRIPE_PUBLISHABLE_KEY`, `GOOGLE_PAY_ENABLED=true`,
   `GOOGLE_PAY_PROCESSOR=stripe` (`GOOGLE_PAY_ENVIRONMENT=TEST`
   until step 2 is done).
2. For **production**: register the site domain with Stripe
   (Dashboard → Payment method domains — required for Google Pay via
   Stripe), and because the button is hand-rolled on our domain,
   also a **Google Pay & Wallet Console** business profile with the
   domain submitted and approved (Google requires merchant ID +
   domain review for PRODUCTION; TEST needs none of this).

Until both are configured the endpoint returns
`503 google_pay_not_configured` and the button is not rendered. No
Google Pay charge can occur before then — by design, not by omission.

## 4. Connect GitHub — OAuth app (Samuel)

**Status: DONE and live (2026-12-04).** Kept as the rebuild reference.

Separate from the social-login GitHub app (that one must never hold
repo scope):

1. GitHub → **Settings → Developer settings → OAuth Apps → New OAuth
   App**:
   - Application name: `AetherMind (repo connect)`
   - Homepage URL: `https://aethermind-site.onrender.com`
   - Authorization callback URL (must match exactly):
     `https://aethermind-api-5xm2.onrender.com/v1/auth/github/connect/callback`
2. Create it, generate a client secret.
3. In Render → `aethermind-api` → Environment, add
   `GITHUB_CONNECT_CLIENT_ID` and `GITHUB_CONNECT_CLIENT_SECRET`
   (you paste the secret there yourself), then redeploy.
4. Test: dashboard → **GitHub** → **Connect GitHub** → approve on
   GitHub → you return connected; your repos (including private)
   list with **Use with Agent** buttons.

The flow requests `repo` scope. Tokens are stored server-side only,
encrypted at rest, never returned to the browser, and are deleted
and revoked at GitHub on disconnect.
