# Customer accounts & login

Status: **implemented** (2026-12-04, branch `market-sale`). Customers can
register, sign in, and manage their own API keys from the web dashboard.
This document records the design choices and the known gaps, honestly.

## What was built

### Accounts (API)

| Endpoint | Auth | Purpose |
|---|---|---|
| `POST /v1/auth/register` | public (rate-limited) | Create a trial-tier account; returns a session token |
| `POST /v1/auth/login` | public (rate-limited) | Verify credentials; returns a session token |
| `GET /v1/auth/me` | JWT | The signed-in user's profile (id, email, tier) |
| `POST /v1/auth/logout` | JWT | Client-side logout (see "Sessions") |
| `GET /v1/auth/keys` | JWT | List the caller's own API keys (never the raw values) |
| `POST /v1/auth/keys` | JWT | Mint a key — the raw key is returned **once** |
| `DELETE /v1/auth/keys/{key_id}` | JWT | Revoke one of the caller's own keys |
| `GET /v1/auth/usage` | JWT | Account-level usage: totals across the caller's keys + per-key breakdown |
| `POST /v1/auth/password-reset/confirm` | public (rate-limited) | Complete an admin-issued password reset |
| `POST /v1/admin/password-reset-token` | admin-tier API key | Mint a one-time reset token for a customer |

- Users live in the `users` table (Postgres in production via the same
  store as repos/usage; in-memory fallback for local development).
  Columns: id, unique email, **bcrypt password hash**, tier (default
  `trial`), created_at, is_active. Plaintext passwords are never
  stored, logged, or returned.
- Emails are normalised (trim + lowercase) and validated; passwords
  must be 8–200 characters.
- **No user enumeration**: unknown email and wrong password return the
  identical `401 {"detail": "Invalid email or password."}`, the
  unknown-email path still pays a bcrypt verify against a dummy hash,
  and duplicate registration returns a generic 400 that does not
  confirm the account exists.

### Sessions

Stateless **JWT (HS256)**, signed with `SECRET_KEY`, lifetime
`ACCESS_TOKEN_EXPIRE_MINUTES` (60). The dashboard stores the token in
`localStorage` on the site origin and sends it as
`Authorization: Bearer …`.

Why not httpOnly cookies: the site and the API are different origins,
and CORS credentials are deliberately disabled (auth travels in
headers, wildcard origins are refused). A cookie session would need
`SameSite=None` + credentialed CORS — a bigger attack surface than a
short-lived bearer token for this product. The trade-offs are stated,
not hidden:

- logout is client-side: the token remains technically valid until it
  expires (≤60 minutes);
- a token stolen from `localStorage` is usable until expiry — the
  short lifetime is the mitigation; refresh tokens / server-side
  revocation are a future hardening step.

### API key linking

- User keys use the **same format and SHA-256 hash scheme** as
  env-configured keys (`scripts/generate_api_key.py`). Only the hash is
  stored (`user_api_keys` table: hash, key id, user id, label,
  timestamps, revoked_at).
- The API-key middleware checks env hashes first (unchanged — Samuel's
  admin key path is untouched), then the user store. Revoked keys and
  keys of inactive users are rejected.
- A user key's isolation identity is its key id — the same identity
  used for repo workspaces and usage counters — and its **quota tier
  is the account's tier**, recorded on the request by the middleware.
- Isolation is enforced by scoping every query to the authenticated
  user: listing/revoking/usage only ever touch the caller's own keys;
  another user's key id is a plain 404.

### Rate limiting

Credential endpoints have a dedicated in-memory limiter on top of the
general /v1 limiter: `AUTH_RATE_LIMIT_ATTEMPTS` (10) per
`AUTH_RATE_LIMIT_WINDOW_SECONDS` (900), counted per client IP and per
IP+email, returning 429 with `Retry-After`. Same single-instance
caveat as the general limiter (Redis is the multi-instance upgrade).

### Web pages

- `site/login.html` — sign-in / create-account (the trial CTA links
  here with `#register`). Honest states: loading, API errors, 429s.
- `site/dashboard.html` — real account view calling the live API:
  account email/tier, usage vs quota (account totals + per-key),
  key create/list/revoke (raw key shown once, with copy + "use in this
  browser"), ingested repositories and an ingest form (these need a
  raw key, so the dashboard keeps an explicitly user-activated key in
  `localStorage` on their device — never sent anywhere except the
  AetherMind API). The landing page's dashboard section remains a
  clearly-labelled sample preview and links here.
- Landing page: "Log in" in the nav, trial CTAs on the hero and
  pricing cards point at registration, and key acquisition copy is now
  self-service (it previously said "email the founder").

## Known gaps (stated plainly)

1. **Password reset is admin-issued only.** No email provider is
   configured, so there is no emailed reset link — and the site does
   not pretend otherwise (the login page says resets come from
   support). Flow: an admin-tier API key calls
   `POST /v1/admin/password-reset-token {email}` → receives a one-time
   token (1-hour default lifetime, hash stored) → hands it to the
   customer out-of-band → the customer submits it with a new password
   to `POST /v1/auth/password-reset/confirm`. Tokens are single-use.
   Note: issuing tokens requires a key mapped to the `admin` tier —
   the same one-line `AETHERMIND_API_KEY_TIERS` Render step documented
   in `docs/final-stage.md` for Samuel's own key.
2. **No email verification** on registration (no email provider).
   Accounts are usable immediately; verification arrives with the
   email provider decision.
3. **Tier upgrades are manual.** Self-service registration always
   starts at `trial`; moving a customer to starter/pro is an operator
   action on the user row (plus their key inherits it automatically).
   Billing/checkout is not integrated.
4. **Stateless sessions** — no per-session revocation before expiry
   (see "Sessions").

## Addendum (2026-12-04, launch-essentials pass)

- Social login shipped separately — see `docs/oauth-setup.md`.
- Account settings endpoints added: `POST /v1/auth/change-password`
  (invalidates other sessions, returns a fresh token),
  `POST /v1/auth/logout-all`, `DELETE /v1/auth/me` (password-confirmed,
  full data cleanup — note: social-only accounts have no known
  password, so their deletion route is via support verifying control
  of the provider account), and TOTP 2FA (`/v1/auth/2fa*`,
  `/v1/auth/login/totp`). Design record: `docs/launch-essentials.md`.
  The stateless-JWT design note is amended: logout-all and password
  changes are enforced via a per-user `tokens_valid_after` cutoff
  checked against token `iat`.

## Live verification (2026-12-04, production)

Verified end-to-end against the deployed services after the
`market-sale` push (remote `bac569dc`): health/ready green
(database + redis ok); a throwaway account registered (201, trial
tier), signed in, fetched `/v1/auth/me`; a user key was created,
called `/v1/usage` (trial limits) and `/v1/search` (5 hits), and the
search counted in `/v1/auth/usage`; a second account saw none of the
first account's keys and got 404 revoking one; after revocation the
key was rejected (401); Samuel's env-configured key was unaffected.
`login.html` and `dashboard.html` serve from the site service and the
landing page links resolve. The two throwaway accounts
(`edith-verify-20261204@aethermind-test.dev`,
`edith-verify2-20261204@aethermind-test.dev`) remain in the production
database — there is no delete-account endpoint; the first account's
only key was revoked during verification, the second never had one.
Admin reset-token issuance returned 403 with Samuel's key because his
key is not yet mapped to the `admin` tier in Render env (the same
one-line step noted in gap 1 / `docs/final-stage.md`); the reset flow
itself is covered by unit tests.

## Configuration

No new required env vars. Relevant existing/optional settings:

- `SECRET_KEY` — signs JWTs (already set on Render; rotate = all
  sessions invalidated).
- `ACCESS_TOKEN_EXPIRE_MINUTES` — session lifetime (default 60).
- `AUTH_RATE_LIMIT_ATTEMPTS`, `AUTH_RATE_LIMIT_WINDOW_SECONDS`,
  `AUTH_RATE_LIMIT_ENABLED` — credential limiter (defaults 10 / 900 / on).
- `PASSWORD_RESET_TOKEN_EXPIRE_MINUTES` — reset token lifetime (60).
- `AETHERMIND_CORS_ALLOWED_ORIGINS` — must include the site origin
  (already configured for the live site); `Authorization` is now in the
  allowed headers and `DELETE` in the allowed methods.
