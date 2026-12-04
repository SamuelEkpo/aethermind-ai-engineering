# AetherMind — final stage (2026-12-04)

What this stage shipped, how it works, and its honest limits.
Implemented on branch `market-sale` on top of the market-sale MVP
(customer repo ingestion, settled pricing, OpenRouter generation).

---

## 1. Persistence — ingested repos survive restarts

**Before:** the per-customer repo registry lived only in process
memory. Indexes were saved to disk, but after a restart the registry
was empty until every customer re-ingested.

**Now** (`apps/api/core/persistence.py`, `apps/api/main.py`,
`apps/api/core/customer_repos.py`):

- On ingest, the registry row **and the serialised BM25 index** are
  written to the database (Neon Postgres in production) in a
  `customer_repos` table keyed by `(customer_id, repo_id)`, alongside
  the on-disk workspace + `registry.json` + saved index file.
- On startup, the API restores every registered repo **from the
  stored index payload** — no re-clone, no network needed. Disk
  registry entries fill any gaps (e.g. repos ingested while the DB
  was briefly down). A registry row with neither payload nor disk
  index is re-cloned from its registered public URL as a last resort,
  and one bad repo never blocks startup.
- If no database is reachable, the store falls back to in-memory
  state plus the disk layer, and logs that fallback loudly. On a host
  with an ephemeral filesystem *and* no database, persistence still
  cannot survive a restart — in production the database is wired, so
  this does not apply.

**Limits:** the stored index is a snapshot from ingest time; a repo
that changes upstream is not refreshed until the customer re-ingests
(webhook re-indexing remains future work). Index payloads live in a
TEXT column — fine at the current 50 MB repo cap; very large indexes
would eventually want object storage.

## 2. Quota enforcement — monthly allowances in code

**Before:** the pricing tiers' monthly allowances were contractual
only. **Now** (`apps/api/core/quota.py`):

- Counters per API key per calendar month (UTC), stored in the
  `api_usage` table (same persistent store, so they survive
  restarts), incremented **only for successful** searches and
  generations.
- Tier limits from the settled pricing:

  | Tier | Searches/mo | Generations/mo |
  |---|---|---|
  | Free Trial (`trial`) | 200 | 25 |
  | Starter (`starter`) | 2,000 | 200 |
  | Pro (`pro`) | 10,000 | 1,000 |
  | Custom (`custom`) | 100,000 default | 10,000 default |
  | Admin (`admin`) | unlimited | unlimited |

- Tier assignment is env-configured, no code change or redeploy of
  code needed — set on the API service:

  ```
  AETHERMIND_API_KEY_TIERS=<key_id>:<tier>[,<key_id>:<tier>...]
  ```

  where `key_id` is the short non-secret id derived from a key's hash
  (first 12 hex chars; also printed by the key tooling/logs).
  Unmapped keys default to `trial` (`AETHERMIND_QUOTA_DEFAULT_TIER`).
  **Samuel's own key id is `82a06d76a217`** — to lift his key off the
  trial allowance, set `AETHERMIND_API_KEY_TIERS=82a06d76a217:admin`
  in the Render environment (dashboard step; env values cannot be
  changed from the repo).
- Over the limit, requests get **429** with a JSON body:
  `error: monthly_quota_exceeded`, the kind (`searches`/`generations`),
  tier, used/limit, period and the reset date.
- `GET /v1/usage` returns the caller's tier, period and used/limit
  for both allowances, so customers can see a 429 coming.
- `AETHERMIND_QUOTA_ENABLED=false` disables enforcement (counters
  still visible via `/v1/usage` reporting `quota_enforced: false`).

**Limits:** check-then-record is not transactional across processes;
on the current single-instance deployment that is exact, and the DB
increments themselves are atomic per row. Trial *duration* (14 days)
was originally a commercial process, not a code timer; since the
2026-12-04 audit fix pass it is enforced in code — see
`docs/audit-fix-pass.md`.

## 3. Launch page — Obsidian design

`site/index.html` rebuilt in the chosen Obsidian Developer Dark
language (dark charcoal, emerald accents, mono details): landing +
pricing with the settled tiers, data-handling statement, honest
limits, links to the production API and its docs, a clearly-labelled
**sample** dashboard preview (no invented customer data presented as
real), and the Custom tier's "Talk to support" route (mailto to the
founder address already used on the page).

## 4. Private repositories — assessed, designed, not shipped

See `docs/private-repos.md`. Summary: the recommended path is
short-lived, per-request credentials (GitHub App installation tokens
preferred) that are used only in memory for the clone, never stored,
logged or persisted. It is **not shipped in this pass**: the token
handling cannot be tested securely end-to-end here (no test GitHub
App, and subprocess env/askpass plumbing needs its own adversarial
review). Public-repo ingestion is unaffected.

## 5. Live verification (2026-12-04, after deploy of this stage)

Verified against the production services by Edith:

- `GET /health/ready` → database ok, Redis ok.
- `GET /v1/usage` with a customer key → tier, period and allowances
  returned; counters start at 0 for the new period.
- `POST /v1/generate {"model": "external"}` → real completion from
  the OpenRouter free model (`backend_kind: "external"`); the
  generation counter incremented to 1 afterwards.
- `POST /v1/repos/ingest` (itsdangerous) → 28 files / 81 chunks;
  `GET /v1/search?repo_id=…` returned real hits from that repo; the
  search counter incremented to 1 afterwards.
- Restart persistence: the repo ingested above was still listed and
  searchable after a subsequent redeploy restarted the service —
  restored from the database registry, with no re-ingest.
  (This section's own deploy is the restart that proved it.)
- Launch page serves the Obsidian design with the settled pricing.

## 6. Still outstanding (not code)

- Samuel's read-through/approval of the data-handling statement
  (`docs/market-sale.md` §3) — published on the launch page in the
  meantime per his go-live instruction.
- Setting `AETHERMIND_API_KEY_TIERS` for Samuel's key (above) and for
  future customers as keys are issued.
- OpenRouter runs on the free model tier (~50 generations/day
  provider-side) until credit is added; paid tiers should move to the
  recommended Qwen3-Coder-Next by env change only.
