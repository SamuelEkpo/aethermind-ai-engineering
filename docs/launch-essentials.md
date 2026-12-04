# Launch essentials — research, decisions, and what shipped

Written 2026-12-04, after customer accounts + social login. Question:
*what else do customers and current best practice expect from a
developer-API SaaS at launch, given this stack (FastAPI + Postgres +
static site, no email provider, free-tier hosting)?* Each candidate
was evaluated for value, effort and risk; the high-value/low-risk set
was implemented in the same pass. This document is the record.

## Sources consulted

- DevRel Bridge, "How to launch an API or SDK: a checklist" —
  the quickstart is the single most valuable launch item; measure
  time-to-first-call; self-serve keys with no manual approval.
  https://devrelbridge.com/blog/devtool-launch-checklist
- MakerHunt, "How to Ship a Public API Your First Customers Will
  Actually Use" — prefixed keys shown once, one consistent error
  format, clear rate limits with 429 + Retry-After, a quickstart that
  gets a new key to a first successful call in five minutes.
  https://makerhunt.io/studio/how-to-ship-a-public-api-your-first-customers-will-use
- SaaS Review Hub, "API-First SaaS: Design, Security & Monetization" —
  OpenAPI as canonical spec, interactive docs, short-lived tokens,
  published support channels.
  https://saas-review-hub.contentwave.net/article/api-first-saas-guide-to-designing-securing-monetizing-apis
- IETF RFC 9331 (RateLimit header fields) and provider practice
  (GitHub/Stripe `X-RateLimit-*`) — quota state belongs in response
  headers so clients can pace themselves.
  https://yutils.jdgrid.com/en/guides/rate-limiting-strategies
- NIST SP 800-63B / RFC 6238 practice for TOTP — 160-bit secrets,
  ±1 step window, each code accepted once (replay protection),
  recovery codes ≥64 bits, hashed, single-use; verification
  rate-limited. https://www.softwaresecurity.com/domains/identity-crypto/authentication/mfa-account-takeover/

## Evaluation and decisions

| Candidate | Value | Effort | Risk | Decision |
|---|---|---|---|---|
| Dashboard onboarding quickstart (copy-paste curl with the user's own key) | High — time-to-first-call is *the* launch metric | Low | None | **Implemented** |
| API docs link + interactive examples | High | Low | None | **Implemented** (Swagger UI already live; linked from dashboard + quickstart) |
| Usage/billing page: tier, settled pricing, upgrade path | High | Low | Misleading billing claims if faked — avoided by stating manual upgrades plainly | **Implemented** (Plan & billing section; upgrades via support until card billing exists) |
| Account settings: change password | High | Low | Low | **Implemented** (+ invalidates other sessions) |
| Account deletion with data cleanup | High (privacy expectation, GDPR-style right) | Medium | Irreversible — password-confirmed, tested end-to-end | **Implemented** |
| Session security: logout-all | Medium-high | Low (cutoff timestamp + iat check) | 1-second granularity documented | **Implemented** |
| TOTP 2FA | High for a developer tool | Medium (stdlib RFC 6238; no external service) | Lockout — mitigated by single-use recovery codes + support path | **Implemented** |
| Quota headers on API responses | Medium-high | Low | Must be computed from real counters — they are | **Implemented** (`X-Quota-*` on /v1/search, /v1/generate, /v1/usage; CORS-exposed) |
| Public status page | Medium | Low | Must be fed by real health data — it is (/health/ready, client-side) | **Implemented** (site/status.html) |
| Terms & privacy pages | High (trust + store/listing expectations) | Low | Legal overreach — written from actual system behaviour, founder-drafted, flagged for legal review before scale | **Implemented** (site/terms.html, site/privacy.html) |
| Changelog page | Medium | Low | Listing unshipped items — only live changes listed | **Implemented** (site/changelog.html) |
| Support contact surfacing | Medium | Trivial | None | **Implemented** (footer on every page + status page) |
| Email verification | Medium-high | Blocked | Cannot work honestly with no email provider | **Designed, deferred at the provider boundary** (below) |
| Passkeys / WebAuthn | Medium-high (phishing-resistant; NIST-preferred) | High (ceremony + attestation + recovery edges) | Medium | **Deferred** — TOTP covers the launch need; revisit after launch |
| SDKs / client libraries | Medium | Medium-high | Maintenance drag pre-traction | **Deferred** — OpenAPI spec is published; generate later |
| Sandbox/test-mode keys | Medium | Medium | Split-brain data model | **Deferred** — trial tier serves the evaluation purpose |
| Self-serve card billing | High eventually | Blocked on provider account (Stripe/Paystack decision + Samuel's signup) | Money handling | **Deferred** — manual upgrades documented honestly on the billing section |

## What was implemented (this pass)

API:
- `POST /v1/auth/change-password` — verifies current password, bumps
  the session cutoff (other sessions die), returns a fresh token.
- `POST /v1/auth/logout-all` — session cutoff = now. Sessions are
  stateless JWTs, so invalidation is a per-user `tokens_valid_after`
  timestamp checked against each token's `iat` (whole-second
  granularity: a token minted in the same second as the cutoff
  survives, so a fresh login right after logout-all is never stillborn).
- TOTP 2FA (`apps/api/core/totp.py`, stdlib RFC 6238):
  `GET /v1/auth/2fa`, `POST /v1/auth/2fa/setup|confirm|disable`,
  `POST /v1/auth/login/totp`. 160-bit secrets, ±1 step window,
  last-step replay protection, 8 recovery codes × 65 bits stored as
  SHA-256 hashes and burned on use; challenge tokens are 5-minute
  single-purpose JWTs; all credential endpoints share the login rate
  limiter. Login returns `requires_totp` + `challenge_token` instead
  of a session when 2FA is on — no partial session exists.
- `DELETE /v1/auth/me` — password-confirmed account deletion: user,
  keys, identities, TOTP, reset tokens, session state, plus every
  key's persisted repos, usage counters, runtime registry entries
  and on-disk workspaces.
- `X-Quota-*` headers (tier, period, used, and limit/remaining where
  the tier is limited) on search/generate/usage, from the same
  counters quota enforcement uses; exposed via CORS.

Web:
- Dashboard: Quickstart section (curl examples that fill in the
  browser's active key), Plan & billing (tier + settled pricing +
  honest manual-upgrade path), Account settings (change password,
  2FA enrolment incl. one-time recovery-code display, logout-all,
  delete account), support links everywhere.
- Login page: TOTP code step when the account requires it.
- New pages: status (live from /health/ready), terms, privacy
  (from the actual data-handling behaviour), changelog.
- Footers on all pages link terms/privacy/status/changelog/support.

## Deferred at a decision boundary: email verification

Everything except delivery is designed, mirroring the OAuth pattern
(code complete up to Samuel's credential step):

1. Add `email_verified` (users) + an `email_verification_tokens`
   table (same shape as `password_reset_tokens`: hash-only, expiry,
   single-use) — schema + store methods, ~1 hour.
2. On register, mint a token and hand it to a mailer module
   (`core/mailer.py`) whose only job is `send(to, subject, body)`.
3. `GET /v1/auth/verify-email?token=…` marks the account verified;
   unverified accounts keep trial access but cannot create keys
   (policy switch in one place).
4. **The blocked step is Samuel's**: choose an email provider —
   Resend, SendGrid, Postmark or AWS SES (the same open decision as
   Skyline's notification provider; one choice can serve both) —
   create the account, verify the sending domain, and set
   `EMAIL_PROVIDER` + `EMAIL_API_KEY` + `EMAIL_FROM` in Render.
   The mailer ships with the provider adapters stubbed to fail loudly
   (`NOT_CONFIGURED`, like Skyline's delivery log) until then — we
   will not fake a "verification email sent" state.
5. The same mailer then unlocks emailed password-reset links,
   replacing the admin-issued token flow, and sign-in alerts.

Until step 4, registration stays open without verification — the
current honest position, already stated in the privacy policy.

## Live verification (2026-12-04, after deploy of this pass)

Verified against production by Edith (15/15 checks):

- New pages serve: status, terms, privacy, changelog (200).
- Throwaway account `edith-final-20261204@aethermind-test.dev`:
  registered; created a key; `X-Quota-Tier: trial` and
  `X-Quota-Searches-Limit: 200` headers present on `/v1/usage`
  (values match the real counters — Samuel's own key shows
  searches used 2 / generations used 1 for the period);
- TOTP enrolled and confirmed live; password login then stopped at
  the challenge (no session issued); challenge + next-step code
  produced a working session;
- change-password succeeded and the old password was rejected;
- the account then deleted **itself** via `DELETE /v1/auth/me` —
  afterwards login returns 401 and the deleted key returns 401, so
  no throwaway data from this pass remains in production.
  (The two accounts from the earlier accounts-pass verification —
  `edith-verify-20261204@…` and `edith-verify2-20261204@…` — predate
  self-service deletion and are still in the database; they hold no
  active keys. Samuel/admin can remove them, or they can self-delete
  via support-issued resets.)

## Also outstanding (Samuel-only, unchanged by this pass)

- OAuth provider credentials (docs/oauth-setup.md) — Google/GitHub
  free and quick; Apple needs the paid Developer Program.
- `AETHERMIND_API_KEY_TIERS` admin mapping for Samuel's own key
  (docs/final-stage.md).
- Email provider choice (above) — unlocks verification + reset emails.
- OpenRouter credit purchase → paid model (env change only).
- Data-handling statement read-through (the privacy page now embodies
  it; approval still Samuel's).
