# Deployment — prep status (2026-12-03)

Status: **prepared and verified locally, not yet deployed.** No code has been
pushed and no public URL exists yet. One decision from Samuel is needed:
which hosting platform (see Options below).

## What the repo ships with

- `infrastructure/docker/api.Dockerfile` — python:3.11-slim, uvicorn on :8000,
  healthcheck on `/health`. Production command:
  `uvicorn apps.api.main:app --host 0.0.0.0 --port 8000`
- `docker-compose.yml` — api + postgres:16 + redis:7 + mlflow, with healthchecks.
- `.github/workflows/ci.yml` — lint + mypy + tests on push/PR. **No deploy workflow.**
- No Vercel / Render / Fly / Railway / Hugging Face config exists in the repo.

## Verified locally (2026-12-03, this machine — no Docker daemon available here)

- Full test suite: **220 passed** (coverage 94%, above the 90% floor); ruff clean.
  - Note: under this VM's default `NO_PROXY` (bracketed IPv6 entries) exactly one
    test fails because httpx cannot parse that variable when building a default
    client. With a clean `NO_PROXY=localhost,127.0.0.1` all 220 pass. This is an
    environment quirk, not a code bug — but set a clean `NO_PROXY` on any host
    where the external model backend is enabled.
- Production command run locally with a production `.env`:
  - `GET /health` → `{"status":"ok"}`
  - `GET /health/ready` → `degraded` (database/redis unavailable — expected here:
    no Postgres/Redis running on this machine; the `.env` points at the compose
    service names `postgres` / `redis`)
  - `GET /v1/models`, `GET /v1/model` → local lm_tiny model (925,184 params)
  - `POST /v1/generate` → works with the local checkpoint
  - `GET /v1/search?q=RepoIndex` → works (97 files / 860 chunks indexed)
- Docker-image contents simulated (only the files the Dockerfile copies):
  the API imports and serves, `/health` ok, `/v1/search` works, but
  **`/v1/generate` returns 503** — see Limitations.

## Fixes made during deployment prep (uncommitted, need review)

1. `pyproject.toml`: `sqlalchemy` → `sqlalchemy[asyncio]` — greenlet was missing
   everywhere, so the async DB engine could *never* connect in production.
   Verified: DB errors are now plain connection errors, not greenlet errors.
2. `infrastructure/docker/api.Dockerfile`: also copy `README.md` (pyproject
   declares it as the package readme) and `apps/__init__.py` (package structure).
3. `.dockerignore` added — the build context previously included the local
   `.venv` (~2 GB), `.git`, caches and any real `.env`.
4. A local `.env` was generated (gitignored, never committed) with a random
   `SECRET_KEY` and consistent Postgres credentials, `APP_ENV=production`,
   `APP_DEBUG=false`. A deployment platform needs these values set as its own
   env vars / secrets — they are not in git.

## Limitations of the current Docker image (by design, for now)

- Checkpoints are gitignored and **not** copied into the image, and the image
  installs only base dependencies (no torch / `[ml]` extra). So a deployed
  container serves `/health`, `/health/ready`, `/v1/models` (empty) and
  `/v1/search` over the app code, but generation needs one of:
  - a checkpoint volume mounted at `training/checkpoints` **and** the `[ml]`
    extra installed, or
  - an external OpenAI-compatible backend configured
    (`EXTERNAL_LLM_BASE_URL` + `EXTERNAL_LLM_MODEL` [+ API key]).

## Environment variables a deployment needs

Required: `SECRET_KEY` (real random value), `APP_ENV=production`, `APP_DEBUG=false`.
For full readiness (`ready` instead of `degraded`): `DATABASE_URL`
(postgresql+asyncpg://…) and `REDIS_URL` pointing at provisioned Postgres/Redis.
Optional: external model vars above; `DEVICE=cpu` unless on GPU.

## Options for Samuel (pick one)

- **A. Hugging Face Spaces (Docker, free tier)** — best fit for a demo of an ML
  API: uses the existing Dockerfile, no server to manage. Needs: a free HF
  account + token from Samuel, and accepting that generation stays 503 unless
  a checkpoint/external backend is added. Vercel and Cloudflare connectors are
  present in this environment but **not connected**; no Render/Fly/Railway
  connector exists here.
- **B. A VPS / any Docker host with docker-compose** — the repo's own documented
  path; the only option that gives full readiness (Postgres + Redis + MLflow)
  and can mount a checkpoint volume. Needs: a server Samuel controls (or wants
  to rent — possible paid cost) and SSH/host details.
- **C. GitHub-only step first** — push the reviewed changes to
  `SamuelEkpo/aethermind-ai-engineering` (GitHub is connected, account
  SamuelEkpo) so CI runs, and deploy after. Needs: Samuel's review of the
  uncommitted changes listed in the deployment report.

Nothing has been pushed or published. Deployment is blocked only on this
platform choice (and, for A/B, the account/host details above).

## Phase 1 migrations (Alembic) — stamp-don't-run on production

Technical Spec V3 §4. The chain is `0001_baseline_existing_schema`
(the twelve pre-Phase-1 tables, frozen DDL), `0002_phase1_object_model`,
`0003_audit_events`, `0004_seed_model_catalogue`.

- **Fresh databases** (tests, new environments): `alembic upgrade head`
  builds the full schema. Verified by
  `tests/unit/test_alembic_migrations.py`.
- **The existing production database** was created by the legacy
  `create_all` path, so its pre-existing tables already exist: **stamp,
  do not upgrade through 0001**:

  1. `alembic stamp 0001` (marks the baseline as applied without
     running its DDL).
  2. `alembic upgrade head` (applies 0002–0004: the Phase 1 tables,
     audit events, and the model catalogue seed).
  3. Only after the stamp is verified, flip `PERSISTENCE_DDL_MODE` to
     `migrations` on the API service and redeploy.

  Until that flip, the default `ensure` mode keeps `create_all`
  behaviour for the pre-existing tables and additionally ensures the
  Phase 1 tables exist (additive only; nothing is dropped or altered).
  This stamp/flip sequence is an operator action at a time Samuel
  chooses — it is **not** part of the Phase 1 code change.
- `alembic downgrade` is supported for every revision; downgrading
  0002/0003 drops Phase 1 tables and their data with them.
