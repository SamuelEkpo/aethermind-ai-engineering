# Payments setup — Paystack, Google Pay, and the GitHub OAuth app

Everything in this pass that needs an operator account lives here.
**Golden rule: keys are entered by Samuel directly in the Render
dashboard environment — never pasted in chat, never committed.**

Current state after this build (honest):

- **Paystack checkout/webhook/callback code is live** but *inactive*
  until `PAYSTACK_SECRET_KEY` is set. Without it, the checkout
  endpoint returns `503 payments_not_configured` and the dashboard
  says upgrades are arranged with support. No charge path exists.
- **Google Pay via Paystack checkout** works through the same
  checkout once the channel is enabled in the Paystack Dashboard and
  one env flag is set (below) — it runs on Paystack's own Google
  merchant profile, so **no Google Console account is needed** for
  this route.
- **Google Pay standalone button (Stripe processor)** is built and
  stays inactive until Stripe keys + Google Pay flags are set; it is
  the alternative route, not a requirement.
- **Connect GitHub** is built and inactive until the OAuth app below
  is created and its two env vars are set.

---

## 1. Paystack — account and TEST key (Samuel)

1. Create/log in to the account at <https://dashboard.paystack.com>.
2. Make sure the dashboard is in **Test Mode** (toggle top-right).
3. Go to **Settings → API Keys & Webhooks** and copy the **Test
   Secret Key** (`sk_test_…`). Keep it out of chat.
4. In the **Render** dashboard → `aethermind-api` service →
   **Environment**, add:
   - `PAYSTACK_SECRET_KEY` = the test secret key (you paste it there
     yourself).
5. Still in Paystack **Settings → API Keys & Webhooks**, set the
   **Webhook URL** to:
   `https://aethermind-api-5xm2.onrender.com/v1/auth/billing/paystack/webhook`
6. Render redeploys on the env change (or trigger a manual deploy).
   The callback URL needs no registration — it is passed to Paystack
   on every checkout initialisation.

### Test run (end-to-end, test mode)

1. Sign in at <https://aethermind-site.onrender.com/login.html>,
   open the dashboard → **Plan & billing**. The upgrade buttons are
   now live (before the key was added they showed the honest
   "not switched on" message).
2. Click **Upgrade to Starter — $14/mo**. You land on Paystack's
   hosted checkout.
3. Pay with a Paystack **test card**, e.g. `4084 0840 8408 4081`,
   any future expiry, any CVV (test cards are listed at
   <https://paystack.com/docs/payments/test-payments/>).
4. You are redirected back to the dashboard with "Payment confirmed".
   Your plan pill shows **starter**, and **Payment history** shows
   the transaction as `paid`.
5. Cross-check in the Paystack dashboard: the transaction exists, and
   **Settings → API Keys & Webhooks** / the webhooks log shows the
   `charge.success` delivery to our webhook (the tier upgrade is
   applied by whichever of callback/webhook lands first; the second
   is an idempotent no-op).
6. Going live later = repeat step 4 with the **live** secret key
   (`sk_live_…`) after Paystack account activation/compliance is
   complete, and flip the dashboard out of Test Mode. Nothing else
   changes.

Failure modes already handled in code: wrong webhook signature →
401 and no upgrade; amount/currency mismatch → acknowledged but
**never** upgraded (logged as an error for review); duplicate
webhook → no-op.

## 2. Google Pay

### Route A — inside Paystack checkout (recommended, no Google account)

Paystack supports Google Pay for businesses in Nigeria, Kenya,
Ghana and South Africa (Visa/Mastercard; sources:
<https://paystack.com/docs/payments/google-pay/> and Paystack's help
centre). Activation:

1. In the Paystack Dashboard, enable **Google Pay**: Developers page
   → **Google Pay** tab → turn it on (Paystack's help centre also
   describes Settings → Preferences → toggle Google Pay). Leave
   **Card** enabled alongside it.
2. In Render → `aethermind-api` → Environment, add
   `PAYSTACK_GOOGLE_PAY_CHANNEL=true` and redeploy.
3. Done: the Paystack checkout now offers Google Pay on supported
   devices, fulfilled by the same webhook/callback path as cards.
   It runs on **Paystack's** Google merchant profile — no Google
   Pay & Wallet Console profile of your own is required for this
   route.

### Route B — standalone button on our own domain (optional, gated)

Only needed if we ever want a Google Pay button rendered on
aethermind-site itself rather than inside Paystack's checkout. What
is built: the dashboard button (Google Pay API, TEST environment,
Stripe gateway tokenisation) and the server charge endpoint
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

## 3. Connect GitHub — OAuth app (Samuel)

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
never returned to the browser, and are deleted on disconnect.
