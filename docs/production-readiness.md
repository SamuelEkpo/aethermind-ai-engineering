# Production readiness — AetherMind (audit, 2026-12-03)

Status: **audit (2026-12-03) with implementation in progress.** §1
(API-key auth), §2 (rate limiting) and §3 (CORS) are now implemented on
this branch — see the "Implemented" notes in those sections. Nothing has
been deployed: the live demo still runs the unprotected `render-demo`
build, and the remaining items (database/Redis accounts, generation
route, pricing) still need Samuel's decisions, listed in §8. The audit
text below is kept as written; implementation notes are appended to each
section so the original findings stay visible. It is grounded in a read
of the code on the `production-prep` branch (based on `render-demo`,
commit 5c15c6c) and in the verified live state of the free demo at
https://aethermind-nrys.onrender.com.

Samuel's definition of "ready for sale" (2026-12-03): a hybrid of
(1) a working version businesses can use, and (2) a public launch page so
people can find it. The launch page is drafted in `site/` in this branch.
This document covers part (1).

## Where the demo stands today (verified live, 2026-12-03)

| Endpoint | Live behaviour | Why |
|---|---|---|
| `GET /health` | `{"status":"ok"}` | liveness only, no dependencies |
| `GET /docs` | 200, interactive OpenAPI | FastAPI default |
| `GET /v1/search` | works (47 files / 129 chunks in the image) | BM25 index built lazily from the image's own code tree |
| `GET /v1/models` | `{"models":[]}` | no local engine loaded, no external backend configured |
| `GET /health/ready` | `degraded` (database + redis unavailable) | no Postgres/Redis provisioned for the demo |
| `POST /v1/generate` | 503 "Model is not loaded" | no checkpoint in the image, no torch/`[ml]` deps, no external backend |

Hosting: Render **free** web service — spins down after ~15 min idle
(~1 min wake), 512 MB RAM, no persistent disk. Fine for a demo; none of
that is acceptable for paying business users.

## 1. Authentication / API keys — DOES NOT EXIST (top gap)

Read of the whole API surface (`apps/api/main.py`, all three routers):

- **There is no authentication or authorisation of any kind.** No
  middleware, no `Depends`, no API-key check, no OAuth. Every route —
  including the compute-bearing `POST /v1/generate` — is open to anyone
  who can reach the URL.
- `Settings.secret_key` and `Settings.access_token_expire_minutes`
  (`apps/api/core/config.py`) look like auth scaffolding but are
  **declared and never used anywhere** (verified by search). The default
  `secret_key` is the literal string
  `"change-me-before-any-real-deployment"` (the live demo already runs
  with a Render-generated value — good — but nothing consumes it).
- The only credential in the codebase is outbound:
  `external_llm_api_key`, sent as a Bearer token to the configured
  external model backend (`packages/model_router/backends.py`).

**What production needs (in order):**
1. Per-customer API keys on all `/v1/*` routes (keep `/health` public).
   A pragmatic v1 is a FastAPI dependency that checks an `X-API-Key`
   header against hashed keys stored in Postgres (the DB work in §4
   becomes the prerequisite). Keys must be issuable/revocable per
   customer — that is also the unit billing/quotas hang off.
2. Only after key-based access works does a dashboard/JWT layer make
   sense; the unused `secret_key`/`access_token_expire_minutes` settings
   are the natural starting point for that, but they are a naming
   head-start, not an implementation.

**Implemented (2026-12-03, this branch — not yet deployed):**
`apps/api/core/security.py` adds `ApiKeyAuthMiddleware` guarding all
`/v1/*` routes. Clients send `X-API-Key`; the server is configured only
with SHA-256 hashes of valid keys (`AETHERMIND_API_KEY_HASHES`,
comma-separated) so a leaked env/config never leaks a usable key, and
comparison is constant-time. `scripts/generate_api_key.py` mints a key
(`am_<label>_<random>`) and prints its hash; revocation = remove the
hash and restart. Missing/invalid keys get a JSON 401. Public routes:
`/health`, `/docs`/`/openapi.json`/`/redoc`, and — deliberately —
`/health/ready`, so load balancers and uptime monitors can poll it (it
exposes only coarse dependency status). **Deviation from the audit's
sketch:** keys live in environment config, not a Postgres table — this
removes the DB as a prerequisite for auth and keeps the demo stack
unchanged. The trade-off is no per-key issuance/revocation without a
restart and no per-key usage records yet; the DB-backed key table
remains the upgrade once Neon is provisioned (§4) and billing needs it.
**Explicit disabled mode:** with no hashes configured, auth is off, the
app logs a loud `api_auth_DISABLED` startup warning, and `/v1` responses
carry an `X-AetherMind-Auth: disabled` header — development only, never
silent. Covered by `tests/unit/test_api_security.py`.

## 2. Rate limiting — DOES NOT EXIST

- No rate limiting anywhere: no `slowapi`, no middleware, no per-IP or
  per-key throttling (verified by search). Request bodies are bounded
  (`GenerateRequest.prompt` ≤ 4,000 chars, `max_new_tokens` ≤ 512,
  search `q` ≤ 500 chars, `k` ≤ 20), which limits per-request cost but
  not request volume.
- Generation is synchronous in the request (`apps/api/routes/generate.py`
  docstring notes a worker queue as a future move), so a handful of
  concurrent `/v1/generate` calls can saturate the single small instance.

**Production needs:** per-API-key rate + concurrency limits (Redis is
the natural store — see §4), a global ceiling as abuse backstop, and —
before any paid marketing push — moving generation behind a queue or at
minimum a concurrency semaphore so one customer cannot starve others.

**Implemented (2026-12-03, this branch — not yet deployed):**
`RateLimitMiddleware` (same module) enforces a sliding-window limit on
`/v1/*`: per API key when a key is presented (bucketed by the key's
hash, so invalid keys and brute-force attempts are throttled too),
otherwise per client IP. Limits are env-configurable
(`RATE_LIMIT_REQUESTS` per `RATE_LIMIT_WINDOW_SECONDS`, default
100/60s; `RATE_LIMIT_ENABLED=false` turns it off). Excess requests get
429 with a JSON detail and a `Retry-After` header. **Limitation, by
design for v1:** counters are in-memory — per process, lost on restart,
and not shared across instances. The Redis-backed limiter (§4) replaces
it when the API scales beyond one instance. Still outstanding: the
`/v1/generate` concurrency cap / queue noted above.

## 3. CORS — NOT CONFIGURED (breaks browser clients)

- `create_app()` in `apps/api/main.py` adds **no `CORSMiddleware`**.
  Server-to-server callers are unaffected, but any browser-based client
  (including a future business dashboard, and the launch page if it ever
  calls the API live) will be blocked by the browser's same-origin
  policy.
- **Production needs:** `CORSMiddleware` with an explicit allow-list of
  origins (never `"*"` once credentials/API keys are involved), driven
  by a new settings value so each deployment controls its own list.

**Implemented (2026-12-03, this branch — not yet deployed):**
`CORSMiddleware` is wired in `create_app()` as the outermost middleware
(so 401/429 responses still carry CORS headers a browser can read),
driven by `AETHERMIND_CORS_ALLOWED_ORIGINS` (comma-separated; empty =
no cross-origin browser access). A `"*"` entry is refused with a
startup warning, and `allow_credentials` is always `False` — auth
travels in the `X-API-Key` header, not cookies. Allowed methods
GET/POST/OPTIONS, allowed headers `Content-Type` and `X-API-Key`.

## 4. Database & Redis — wired, provisioned nowhere, used by no route yet

What the code actually does today:

- The lifespan (`apps/api/main.py`) tries to build an async SQLAlchemy
  engine from `settings.database_url` and a Redis client from
  `settings.redis_url`, and **degrades gracefully** to `None` on
  failure. `/health/ready` then reports each as `ok`/`unavailable`.
  The DB connect is retried at startup (5 attempts, growing 3–8 s
  timeouts with backoff, ~45 s worst case): Neon free-tier compute
  suspends when idle, and a single 3 s attempt lost the race against a
  cold wake in production, leaving the process without a DB until
  restart. Failures are logged with `repr(exc)` — a bare `str()` hid
  that timeout behind an empty error string.
- **No route uses the database or Redis yet** (verified by search: no
  ORM models, no queries outside the health check, Alembic is a declared
  dependency with no migrations in the repo). So provisioning them today
  changes exactly one thing: `/health/ready` flips from `degraded` to
  `ready`. Their real value is as the foundation for §1 (API keys),
  §2 (rate limits) and usage records — which is why they are step one
  of the build sequence, not an end in themselves.
- Connection strings must use the async driver form the code expects:
  `postgresql+asyncpg://…` for Postgres; `rediss://…` (TLS) works with
  `redis.asyncio.from_url` for hosted Redis. Hosted Postgres providers
  hand out `postgresql://…` URLs — the `+asyncpg` must be added.
- Neon's connection string also carries libpq query parameters that
  asyncpg rejects (`connect() got an unexpected keyword argument
  'sslmode'` in the live startup logs, Dec 2026). Fixed:
  `normalize_database_url` in `apps/api/core/config.py` rewrites the
  URL before the engine is created — `sslmode` becomes asyncpg's `ssl`
  (same mode values) and `channel_binding` is dropped; all other URLs,
  including the sqlite URLs used in tests, pass through untouched.
  Tests: `tests/unit/test_database_url.py`; startup retries are covered
  by `tests/unit/test_db_init.py`.

### Options (prices checked against vendor pricing pages, Dec 2026)

| Option | Cost | Notes for AetherMind |
|---|---|---|
| **Neon Postgres (free)** | $0 | 1 GB storage/project, 100 CU-hours/month, scales to zero after 5 min idle, no card. No expiry — the safest free choice. Wake latency after idle is small (sub-second to a few seconds); the app's 3 s init timeout usually absorbs it, and readiness re-checks per request anyway. |
| **Supabase Postgres (free)** | $0 | 500 MB DB, 2 active projects, project **pauses after ~1 week of inactivity**. Pausing is the risk: a paused project makes `/health/ready` flap to degraded until manually unpaused. |
| **Render Postgres** | free tier **expires after 30 days**; paid from **$6/mo** (256 MB) | Same-platform convenience (private networking, one bill). The 30-day expiry makes the free tier a trap for a "set and forget" demo; paid is the honest Render option. |
| **Upstash Redis (free)** | $0 | 250 MB, 500K commands/month, persistent, no card. Speaks the standard Redis protocol, so the existing `redis.asyncio` client works unchanged. |
| **Render Key Value (Redis)** | free tier 25 MB, **in-memory only** (data lost on restart); paid from **$10/mo** (256 MB) | Fine as a cache, weak as the only store for rate-limit/key data. Upstash free is strictly better at $0 for this project. |

**Recommended first production stack (still $0):** Neon free Postgres +
Upstash free Redis + the existing Render free web service. That flips
`/health/ready` to `ready` and unlocks building §1/§2. First paid step
when real customers arrive: Render web service Starter **$7/mo** (stops
the spin-down — the single most "not a demo anymore" upgrade), then
Render Postgres $6/mo or Neon Launch (pay-as-you-go, ~$0.106/CU-hour,
no minimum) if usage grows.

Note the VPS path also still exists: `docker-compose.yml` in the repo
runs Postgres 16 + Redis 7 + MLflow next to the API on any Docker host —
that was the original post-Corvo plan and remains the fallback if
per-service SaaS bills outgrow a small VPS.

## 5. How `/v1/generate` works in production — two real routes

The router (`apps/api/core/routing.py`, `packages/model_router/`) is
already built for both. Neither is configured in the demo.

### Route A — local AetherMind model (on-box)
- `main._try_load_engine()` loads `InferenceEngine` only if a checkpoint
  exists at `MODEL_CHECKPOINT_DIR/lm_tiny` **and** a tokenizer at
  `…/tokenizer/tokenizer.json`. The engine imports torch
  (`packages/inference/engine.py`) — i.e. it needs the `[ml]` extra
  installed. Both Dockerfiles install only base dependencies and
  checkpoints are gitignored/not copied, hence the demo's 503.
- The only checkpoint that exists is the reduced CPU training run
  (lm_tiny, 925,184 params, Click corpus, loss 8.25 → 5.98). It proved
  the pipeline end-to-end; **it is a research checkpoint, not a
  product-quality model.** Serving it to paying customers as "the
  AetherMind model" today would overpromise.
- Serving it also needs disk for the checkpoint (Render free has no
  persistent disk; a paid disk or baking the checkpoint into a private
  image are the options) and enough RAM — 512 MB free tier is tight
  once torch is imported; realistically the $25/mo 2 GB instance.

### Route B — external OpenAI-compatible backend (already coded)
- Set `EXTERNAL_LLM_BASE_URL` + `EXTERNAL_LLM_MODEL` (and optionally
  `EXTERNAL_LLM_API_KEY`); `build_external_backend()` constructs an
  `OpenAICompatibleBackend` against any `/chat/completions` server —
  OpenAI itself, another hosted provider, or a self-hosted open-weight
  server (e.g. the Corvo plan's RunPod/vLLM route).
- Deliberate privacy posture in the code: the external backend is
  **never** the implicit default — a caller must pass
  `{"model": "external"}`, or `EXTERNAL_FALLBACK=true` must be set, so
  customer code is not sent off-box silently. Any production use must
  keep that posture and state it in customer terms.
- Cost shape: per-token API pricing (provider-dependent) or GPU rental
  for self-hosting. This is the only route that gives
  production-quality output **today**, at the price of the flagship
  "our own model" claim not being what serves the request — marketing
  copy (including the launch page) must stay honest about that.

**Recommendation:** launch business v1 on Route B (external backend,
explicit opt-in per customer), keep Route A as the research track until
a checkpoint is trained that Samuel is willing to sell. Decide per
customer segment; the router supports running both at once.

## 6. Observability & logging — basics present, nothing watching

- **Present:** structured logging via structlog
  (`apps/api/core/logging.py`) — JSON output in production mode
  (`APP_ENV=production`), console format otherwise; startup warnings
  when DB/Redis are unavailable; generation failures are logged with
  backend names while upstream error text (which can contain internal
  URLs) is deliberately kept out of API responses. Render captures
  stdout, so logs are viewable in the Render dashboard.
- **Missing:** error tracking/alerting (e.g. Sentry free tier), uptime
  monitoring on `/health` (e.g. UptimeRobot free tier), request-level
  metrics (latency, per-key usage — also the billing input), log
  retention beyond the platform default, and any alerting Samuel would
  actually see (email/WhatsApp) when the service goes down.
- **Also missing for business use:** a status/incident story and
  backups — Neon's point-in-time restore (6-hour window on free) is
  the current ceiling until a paid DB tier.

## 7. Smaller gaps worth naming

- **CI only guards `main`** (`.github/workflows/ci.yml` triggers on
  push/PR to main). The demo deploys from `render-demo`; production
  branching needs a decision (promote to main + auto-deploy, or extend
  CI triggers).
- **`/v1/search` indexes whatever `CODE_INDEX_ROOT` points at** — in
  the demo image that's AetherMind's own code (47 files). A business
  version needs a per-customer story for getting *their* repository
  indexed (upload, git URL, or GitHub App) — currently there is none,
  and the endpoint has no auth or upload path. This is a product build,
  not a config change, and it is the difference between "demo of code
  search" and "code search a business can use on its own code".
- **`packages/agent_engine` is a documented stub** (planner/tools/
  approvals are planned contents, `__all__` is empty). Developer
  automation beyond search/generate does not exist yet — launch copy
  must not imply it does.
- **Secrets hygiene is good so far** (no secrets in git; Render
  `generateValue` for `SECRET_KEY`; `.env` gitignored) and must stay
  that way when DB/Redis/external keys are added — all go in the
  host's env settings, never in the repo.
- **No custom domain / TLS story yet** — Render provides TLS on
  `onrender.com`; a custom domain is a Samuel decision (and needs DNS
  access).

## 8. Sequenced checklist

### Edith can do without Samuel (code & config, no accounts/money)
1. ~~Add API-key auth (§1.1)~~ **Done (2026-12-03)** as middleware with
   env-configured hashed keys instead of the DB table (see §1 note);
   the DB-backed, per-customer key table is still the upgrade path once
   Neon exists. Tests: `tests/unit/test_api_security.py`.
2. ~~Add `CORSMiddleware` with a settings-driven origin allow-list (§3).~~
   **Done (2026-12-03).**
3. Add rate limiting (§2) — **in-memory per-key limiter done
   (2026-12-03)**; still to do: Redis-backed limits once Upstash
   exists, plus a concurrency cap on `/v1/generate`.
4. Wire a production Blueprint/service config: paid-tier-ready
   `render.yaml` variant (or compose file for VPS) with `DATABASE_URL`
   / `REDIS_URL` env slots, `APP_ENV=production`, health check.
5. Add Sentry SDK integration (env-gated) + a `/health` uptime-check
   config; add per-request usage logging fields (key id, route,
   latency, tokens) as the billing/audit foundation.
6. Prepare the external-backend production config (§5 Route B) so it
   is a pure env-var switch once Samuel provides a key/endpoint.
7. Ship the launch page (`site/` in this branch) to a Render Static
   Site or Hugging Face Static Space once Samuel picks the host —
   the page itself is done and deployable as-is.
8. Extend CI to the production branch and add a deploy workflow if
   Samuel chooses GitHub-driven deploys.

### Needs Samuel's decision, account, or money
1. **Create the Neon + Upstash accounts** (free, his sign-in — Edith
   cannot create accounts for him) and paste the connection strings
   into Render env settings. *Unlocks: `/health/ready` → ready, and
   the storage §1/§2 are built on.*
2. **Approve the first paid step** when customers arrive: Render
   Starter $7/mo to stop spin-down (and later the 2 GB instance if
   Route A generation is served locally).
3. **Choose the generation route for paying customers** (§5): external
   provider + provide its API key/budget (Route B), self-host a model
   (RunPod-style GPU cost), or fund a real training run for Route A.
4. **Business decisions:** pricing/packaging (per-key quotas? seats?),
   customer terms — especially the data-handling statement for code
   sent to an external model — and whether customer repos are indexed
   via upload, git URL, or GitHub App (drives the §7 search build).
5. **Custom domain** (buy/point DNS) if the demo URL is not the public
   face; and choosing where the launch page lives (Render Static vs
   Hugging Face Static Space vs the custom domain).
6. **Auth model sign-off:** API-keys-only for v1 (recommended) vs
   investing in accounts/dashboard/JWT now.

## Bottom line

The demo is a genuine, working slice — search is real, the API is real,
the model plumbing is real. What separates it from a sellable business
product is, in order: **(1) identity — API keys + a database to hold
them, (2) protection — rate limits and CORS, (3) a generation route
Samuel is willing to charge for, and (4) an always-on instance.**
Everything except the account creation, the external-model key/budget,
and the business terms is buildable by Edith without Samuel.
