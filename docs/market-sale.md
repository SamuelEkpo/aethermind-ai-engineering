# AetherMind — market-sale readiness (2026-12-04)

> **Status: LIVE (updated 2026-12-04, final stage).** Pricing (§2)
> and provider choice (§1) were APPROVED by Samuel on 2026-12-04; the
> OpenRouter key was subsequently wired (free model tier at launch —
> see docs/final-stage.md §5) and both Render services run the
> `market-sale` branch. The data-handling statement in §3 is
> published on the launch page but still awaits Samuel's final
> read-through. Final-stage additions (persistence of ingested repos,
> monthly quota enforcement in code, Obsidian launch page) are
> documented in docs/final-stage.md.

Verified starting point (2026-12-04): the production API is live at
`https://aethermind-api-5xm2.onrender.com` with `/health/ready`
returning `{"status":"ready","checks":{"database":"ok","redis":"ok"}}`
(Neon Postgres + Upstash Redis), API-key auth, per-key rate limiting
and CORS are implemented, and the launch page is live at
`https://aethermind-site.onrender.com`. This document advances the
three remaining sale blockers: a generation provider, pricing/terms,
and customer repository ingestion.

---

## 1. Generation provider — comparison and recommendation

The existing code needs exactly one thing: an OpenAI-compatible
`POST {base_url}/chat/completions` endpoint
(`packages/model_router/backends.py`, `build_external_backend()` in
`apps/api/core/routing.py`). Config is three environment variables —
`EXTERNAL_LLM_BASE_URL`, `EXTERNAL_LLM_MODEL`, `EXTERNAL_LLM_API_KEY` —
and external generation only ever happens when a caller explicitly
requests `{"model": "external"}` or `EXTERNAL_FALLBACK=true` is set.
No code change is needed for any provider below.

**Cost basis for all estimates:** one typical AetherMind generation
call = ~4,000 input tokens (prompt + retrieved code context; the API
caps prompts at 4,000 characters and output at 512 tokens) and
~500 output tokens.

| Provider / model | Price per 1M tokens (in / out) | Typical call | 10,000 calls | Notes |
|---|---|---|---|---|
| **OpenRouter — Qwen3-Coder-Next** (`qwen/qwen3-coder-next`) | $0.12 / $0.80 | ~$0.0009 | **~$9** | Code-specialised open-weight model (80B MoE, 3B active), 262K context; reported ~70% SWE-bench agentic scores. One OpenRouter key can reach many other models by changing only the model name. |
| OpenAI — GPT-5 mini (`gpt-5-mini`) | $0.25 / $2.00 | ~$0.0020 | ~$20 | Strong general model, 400K context. **Risk:** a secondary report says GPT-5/GPT-5 mini are scheduled for API shutdown on 11 Dec 2026, with the named replacement (GPT-6.1 Terra) priced higher at $1.00 / $5.00 — verify before committing. |
| DeepSeek — `deepseek-flash` | $0.15 / $0.60 off-peak; $0.30 / $1.20 peak (weekday UTC windows) | ~$0.0009 off-peak | ~$9 off-peak, ~$18 peak | OpenAI-compatible at `https://api.deepseek.com`, 1M context, FIM completion support. Peak/off-peak pricing makes costs less predictable, and customer code would be processed by a China-based provider — a data-handling conversation some business customers will want to have first. |
| Groq — GPT-OSS 120B (`openai/gpt-oss-120b`) | $0.15 / $0.60 | ~$0.0009 | ~$9 | OpenAI-compatible at `https://api.groq.com/openai/v1`, extremely fast (~500 tok/s). General-purpose model, not code-specialised, and Groq's self-serve catalogue has churned (several models moved to enterprise-only during 2026). |

### Recommendation — OpenRouter + Qwen3-Coder-Next

1. **Cheapest code-specialised option** at the typical-call size, and
   its per-tier worst-case cost stays under ~$2/customer/month at the
   Pro allowances in §2.
2. **Built for this job:** a coder model, not a general chat model,
   with a 262K context window — ample for the API's 4,000-char prompts
   plus retrieved context.
3. **No lock-in in code:** if Qwen disappoints, switching the
   `EXTERNAL_LLM_MODEL` env value reaches DeepSeek, OpenAI and other
   models through the same OpenRouter key — no redeploy of code, no
   second integration.
4. **Avoids the OpenAI timing risk** above (a model reportedly days
   from shutdown/repricing is a bad foundation for a launch).

**What Samuel must provide (and nothing else):** create the OpenRouter
account himself, add **$25 starter credit**, create one API key, and
paste it into the Render environment as `EXTERNAL_LLM_API_KEY` (never
in chat, never in the repo), with
`EXTERNAL_LLM_BASE_URL=https://openrouter.ai/api/v1` and
`EXTERNAL_LLM_MODEL=qwen/qwen3-coder-next`. Keep
`EXTERNAL_FALLBACK=false` so the data-handling promise in §3 holds:
external generation stays explicit opt-in per request.

**Sources (checked 2026-12-04):**
- OpenRouter, Qwen3 Coder Next — pricing $0.12/$0.80 per 1M, 262,144
  context: https://openrouter.ai/qwen/qwen3-coder-next?ref=aiolympus
- Qwen Coder guide — Coder-Next pricing/benchmarks round-up (2026):
  https://qwen-ai.com/qwen-coder/
- OpenAI GPT-5 mini pricing $0.25/$2.00 per 1M, as of 2026-12-02:
  https://www.howmanytokens.io/gpt-5-mini/
- Reported GPT-5 mini shutdown 11 Dec 2026 / replacement pricing
  (secondary source — verify on OpenAI's own pages before relying on
  it): https://tecadmin.net/openai-gpt-5-o3-shutdown-december-2026/
- DeepSeek pricing re-read from DeepSeek's official pricing page,
  updated 2026-11-23 (peak/off-peak, base URL, 1M context):
  https://www.maximem.ai/blog/deepseek-api-pricing-2026 and
  https://sysart.consulting/insights/deepseek-api-enterprise/
  (official figures as of 2026-11-29)
- Groq pricing/catalogue (2026; GPT-OSS 120B $0.15/$0.60):
  https://www.spheron.network/blog/groq-api-pricing-2026 and
  https://javisreview.com/review/groq-review-2026/
  (OpenAI-compatible endpoint, Oct 2026)

---

## 2. Pricing (APPROVED by Samuel, 2026-12-04)

Settled by Samuel on 2026-12-04 — this structure supersedes the
earlier $19/$49/$149 draft. **Approved, but not published or live
yet:** going on sale still waits on the OpenRouter key + $25 starter
credit (§5).

NGN figures use **≈ ₦1,400 per $1** (approximate, 2026-12-04: the
official NFEM rate was ~₦1,384/$ and the parallel market ~₦1,467/$ on
that date — https://www.vanguardngr.com/2026/12/dollar-to-naira-exchange-rate-today-december-4-2026/).
Re-check the rate before publishing.

| | Free Trial | Starter | Pro | Custom |
|---|---|---|---|---|
| Price | **Free for 14 days** (no card required) | **$14/mo** (~₦19,600) | **$45/mo** (~₦63,000) | **Custom pricing** |
| Ingested repositories | 1 | 1 | 5 | Tailored |
| API keys | 1 | 1 | 3 | Tailored |
| Code searches / month | 200 | 2,000 | 10,000 | Tailored |
| Generation calls / month (external, opt-in) | 25 | 200 | 1,000 | Tailored |
| Rate limit (per key) | 10 req/min | 20 req/min | 60 req/min | Tailored |
| Support | Email | Email | Email, priority queue | **Talk to support** — an easy, direct channel to the support team for scoping and help |

**How the limits map to what exists today:** generation is hard-capped
in the API at 512 output tokens per call and rate limiting is
implemented per API key (current global default 100 requests / 60 s).
The per-tier rate limits above are the values to
configure per tier as key issuance is tiered. **Monthly quota
enforcement in code has landed** (final stage, docs/final-stage.md
§2): per-key monthly counters persist in Postgres, over-limit
requests get a 429 with quota details, tiers are assigned via
`AETHERMIND_API_KEY_TIERS`, and `GET /v1/usage` exposes the counters
— the monthly caps may now be advertised as technically enforced.
Provider cost at the
recommended rates is ~$0.02 / ~$0.18 / ~$0.88 per customer/month
(trial / Starter / Pro) even
if a customer uses their *entire* generation allowance, so the tiers
carry the Render Starter upgrade ($7/mo, from the production-readiness
audit) and the $25 provider starter credit comfortably.

---

## 3. Data-handling statement (DRAFT — for the launch page & terms)

> **How AetherMind handles your code**
>
> - **Search indexing stays ours.** When you submit a repository, it is
>   cloned into a workspace isolated to your API key and indexed for
>   search. Only requests made with your key can search your index —
>   no other customer can reach it. Files in which we detect secrets
>   (keys, tokens, passwords) are never indexed.
> - **External generation is opt-in, every time.** Your prompts and
>   code are sent to an external model provider **only** when a request
>   explicitly asks for the external model (`"model": "external"`).
>   There is no silent external sending and no external fallback unless
>   you ask us to enable it. When external generation is used, the
>   provider is the one named in your plan (at launch: OpenRouter,
>   model Qwen3-Coder-Next), and your prompt and the code context in
>   that request are processed under that provider's terms.
> - **No training on your code.** We do not use customer repositories
>   to train models.
> - **Deletion.** Ask us to remove your repository and we delete the
>   cloned workspace and its index.

This matches the behaviour already enforced in the routing code and
promised on the launch page; the statement must be re-checked against
the chosen provider's actual data terms before Samuel approves it for
publication.

---

## 4. Customer repository ingestion — MVP status

Implemented on this branch (`market-sale`): see
`apps/api/core/customer_repos.py`, `apps/api/routes/repos.py`, and the
`repo_id` parameter on `GET /v1/search`.

- `POST /v1/repos/ingest {"git_url": "https://…"}` — authenticated;
  validates the URL (https only, no embedded credentials, no
  localhost/.local/.internal hosts, host must resolve only to public
  IPs), shallow-clones with a timeout into
  `customer_workspaces/<api-key-id>/<repo-id>`, enforces the size cap
  (default 50 MB, oversize workspaces are deleted), strips `.git`,
  builds the BM25 index and saves it next to the workspace.
- `GET /v1/repos` — lists only the caller's ingested repositories.
- `GET /v1/search?q=…&repo_id=…` — searches only the caller's own
  ingested index; another customer's `repo_id` returns 404.
- Without `repo_id`, `/v1/search` behaves exactly as before (the
  built-in demo index) — no existing behaviour changed.

**Still remaining after this MVP:** DNS-rebinding (TOCTOU) hardening
via egress proxy/IP pinning; private-repository support (designed in
docs/private-repos.md — GitHub App tokens preferred — not shipped);
archive-upload ingestion; re-indexing on push/webhook.
**Done since the MVP (final stage):** the per-customer registry and
indexes now persist across restarts (Postgres + disk layers, with
re-clone fallback — docs/final-stage.md §1), and per-key monthly
quota enforcement is implemented in code (§2 above).

---

## 5. Decisions Samuel must make to go live for sale

1. **Provider:** ✅ done — OpenRouter account created and the key
   wired into the production service; generation runs on the free
   model tier (Nemotron 3 Ultra free) until credit is added, at
   which point switching to Qwen3-Coder-Next is an env change only.
   The $25 starter credit was deferred by Samuel until revenue
   starts (a $5 top-up was his stated first step at that point).
2. **Pricing:** ✅ approved by Samuel on 2026-12-04 (the §2 tiers:
   14-day free trial, Starter $14/mo, Pro $45/mo, Custom) and
   published on the launch page.
3. **Terms:** the §3 data-handling statement is published on the
   launch page; Samuel's final read-through is still outstanding.
4. **Deploy:** ✅ done — both Render services run `market-sale`;
   the final stage (persistence, quotas, Obsidian page) deploys
   from the same branch. Remaining dashboard step for Samuel: set
   `AETHERMIND_API_KEY_TIERS=82a06d76a217:admin` on the API service
   to lift his own key off the trial allowance
   (docs/final-stage.md §2).
