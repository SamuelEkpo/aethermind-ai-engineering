# Audit fix pass — 2026-12-04

Fixes for the top findings of `AUDIT-2026-12-04.md` (repo root of the
work area), implemented on `market-sale` and verified live. Tests:
383 passed (364 baseline + 19 new in `tests/unit/test_audit_fixes.py`),
ruff check + format clean on all touched files.

## H-1 — Session secret guard (High)

- `apps/api/core/config.py`: the placeholder default is now the named
  constant `DEFAULT_SECRET_KEY`, and `production_secret_error()`
  reports why a secret is unacceptable in production (unset,
  placeholder, or under `SECRET_KEY_MIN_LENGTH = 32` characters).
- `apps/api/main.py` (`create_app`): with `APP_ENV=production` the API
  **refuses to boot** when `production_secret_error()` complains —
  the same refuse-to-boot pattern Skyline got in its Phase 9.
  Development/test behaviour is unchanged.
- **Operator action still required:** confirm in the Render dashboard
  that `aethermind-api` actually has `SECRET_KEY` set to a long random
  value **and** `APP_ENV=production` (the guard only fires in
  production mode). If `SECRET_KEY` was never set, generate one
  (`python -c "import secrets; print(secrets.token_urlsafe(32))"`)
  and set it in Render → aethermind-api → Environment; every existing
  customer session is invalidated by the change, which is desirable.
  The value must never travel through chat.

## H-2 — Tier entitlement counts enforced (High)

The pricing page promises repo caps (trial 1, starter 1, pro 5) and
API-key caps (trial 1, starter 1, pro 3); the site copy, dashboard
plan table and `docs/market-sale.md` §2 all agree on these numbers,
and they are now enforced in `apps/api/core/quota.py`:

- `enforce_repo_limit()` runs before any clone work in both ingest
  paths — `POST /v1/repos/ingest` (public URL) and
  `POST /v1/auth/github/repos/ingest` (Connect-GitHub, tier taken from
  the account). Counting is per API-key bucket, matching the existing
  isolation model. Re-ingesting a repo the caller already has is a
  refresh and always passes. Refusals are 429 with
  `error: "repo_limit_exceeded"` plus tier/used/limit.
- `enforce_api_key_limit()` runs in `POST /v1/auth/keys`; only active
  (non-revoked) keys count. Refusals are 429 with
  `error: "api_key_limit_exceeded"`.
- `admin` is unlimited; `custom` resolves through the new settings
  `QUOTA_CUSTOM_REPOS` (default 25) and `QUOTA_CUSTOM_KEYS`
  (default 10) — "tailored" per customer, as the site copy says.
- Enforcement applies to new creations only; existing over-limit
  repos/keys are never deleted or revoked by these checks.

## M-1 — Trial lifetime enforced (Medium)

- `settings.trial_duration_days` (env `TRIAL_DURATION_DAYS`, default
  14). A trial **account's** keys stop passing `check_quota` — search,
  generate and agent alike — once the account is older than the
  window, with 429 `error: "trial_expired"` naming the end date.
  Upgrading the account to any paid tier un-expires it immediately
  (the tier is re-read from the account on every request).
- Env-configured keys have no account and are never trial-expired;
  paid/admin tiers are unaffected; login itself still works on an
  expired trial (the customer can sign in and upgrade).
- `GET /v1/auth/me` and `GET /v1/auth/usage` now carry
  `trial_ends_at` / `trial_days_remaining` for trial accounts (null
  otherwise), and the dashboard shows "trial: N days left" next to
  the tier in the header and the plan section.
- Email verification remains deferred at the email-provider boundary
  (unchanged from the audit; it needs Samuel's provider choice).

## M-5 — OAuth state bound to the initiating browser (Medium, preventative)

Providers are still dormant (none configured), so this closes the
login-CSRF gap before any provider is switched on:

- `GET /v1/auth/oauth/{provider}/start` sets an httpOnly cookie
  (`am_oauth_state`, path `/v1/auth/oauth`, 10-minute max-age matching
  the state token) holding the same nonce signed into the state JWT.
  `SameSite=Lax` for Google/GitHub; `SameSite=None` for Apple, whose
  callback is a cross-site `form_post` POST (`Secure` in production,
  as browsers require for `None`).
- The callback compares the cookie against the state's nonce with a
  constant-time compare; missing/mismatched cookie fails the flow
  with the generic `oauth_error=state` redirect. The cookie is
  cleared on success.
- New tests cover: cookie set at start, replay from a cookie-less
  browser fails, wrong cookie fails, matching cookie succeeds. The
  pre-existing OAuth suite passes unchanged (its flows always went
  through `/start` in the same browser).

## Not in this pass

M-3 (CI on `market-sale`, mypy, coverage gate), M-4 (README/render.yaml
describe the demo), M-6 (ingest size cap during clone) and the Low
findings remain as documented in the audit.
