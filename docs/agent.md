# AetherMind Agent — the coding agent

`POST /v1/agent/run` runs a coding agent against a repository the
caller has ingested. It is also available from the dashboard's
**Agent** section. This document describes how it works, its limits,
its quota accounting, its build step, and its safety model.

---

## 1. What it does

Give the agent a repo and a task in natural language:

```json
{ "repo_id": "…", "task": "add input validation to the signup handler" }
```

It returns structured JSON:

```json
{
  "plan":    [ { "title": "…", "query": "…", "file": "…" } ],
  "patches": [ { "file": "app.py", "diff": "--- a/app.py …", "explanation": "…" } ],
  "review_notes": "…",
  "notes":   [ "…" ],
  "usage":   { "llm_calls": 4, "searches": 1, "steps_completed": 1,
               "generations_charged": 4 },
  "build":   { "status": "passed", "stack": "python",
               "log_tail": "…", "fix_attempted": false }
}
```

### The loop

1. **PLAN** — one LLM call breaks the task into an ordered list of
   steps (title, search query, likely file), from the repo's file
   listing. If the model's plan cannot be parsed, the run degrades to
   a single step (the task itself) and says so in `notes` — it never
   crashes on malformed model output.
2. **RETRIEVE + ACT** — per step, the repo's existing BM25 index
   pulls the most relevant code chunks. One LLM call proposes a
   concrete change to one file as a **unified diff** plus a short
   explanation. Every proposed diff is parsed and *machine-applied*
   to an in-memory working copy: a diff that is malformed, targets an
   unknown file, or does not apply cleanly is **discarded** (and noted),
   never returned. Returned patches are therefore guaranteed to apply
   to the indexed snapshot, in order.
3. **REVIEW** — one LLM call self-reviews the combined patches. If it
   returns corrected patches, they are validated the same way against
   the *original* file contents and replace the originals only if
   every one applies. At most **one** correction round.
4. **BUILD** — see §3.

Working files come from the **index snapshot** (chunks merged by line
number), not the on-disk clone, so the agent behaves identically for
freshly ingested repos and repos restored from the persistent
registry after a restart. The indexer already excludes files
containing detected secrets, so the agent never sees them.

## 2. Limits and quota accounting

Hard limits, all env-configurable (`apps/api/core/config.py`):

| Setting | Default | Meaning |
|---|---|---|
| `AGENT_MAX_STEPS_DEFAULT` | 5 | plan steps when the request doesn't say |
| `AGENT_MAX_STEPS_CAP` | 10 | hard cap on steps per run |
| `AGENT_MAX_LLM_CALLS` | 12 | hard cap on LLM calls per run |
| `AGENT_CHUNKS_PER_STEP` | 5 | BM25 chunks retrieved per step |
| `AGENT_MAX_NEW_TOKENS` | 1200 | per LLM call |
| `AGENT_BUILD_TIMEOUT_SECONDS` | 120 | per build/test command |
| `AGENT_BUILD_INSTALL_TIMEOUT_SECONDS` | 180 | per install command |
| `AGENT_ENABLED` / `AGENT_BUILD_ENABLED` | true | kill switches |

A default run costs at most 1 (plan) + steps (act) + 1 (review) +
1 (possible build fix) LLM calls.

**Quota accounting decision:** every *successful* LLM call the run
makes is charged **1:1 against the caller's monthly generation
quota**, recorded through the same `api_usage` accounting as
`/v1/generate` (failed calls are not charged, matching the generate
route's "only successful requests count" rule). `usage.generations_charged`
in the response is exactly the number recorded. The run checks quota
up front (429 when exhausted) and clamps its call cap to the caller's
remaining generation allowance, so a run can never push a customer
over their tier limit. The agent's internal BM25 retrievals are
**not** billed as searches — they are part of the agent run, not
`/v1/search` calls.

**Free-model reality:** production generation runs on OpenRouter's
free tier, ~50 generations/day *account-wide*. Agent runs share that
budget with `/v1/generate`, so heavy agent use will hit provider
rate limits (surfacing as 502s) until OpenRouter credit is added.
The caps above are deliberately economical for this reason.

## 3. The build step

With patches proposed, the agent applies them to an **isolated copy**
of the repo (materialised from the index snapshot into a fresh temp
directory — never the customer's clone, never their GitHub), detects
the stack, and runs the project's own commands:

| Stack | Detection | Commands |
|---|---|---|
| Node | `package.json` | `npm ci`/`npm install`, `npm run build` if defined, `npm test` if defined |
| Python | `pyproject.toml` / `requirements.txt` / `setup.py` / `.py` files | throwaway venv + install, `pytest` if tests exist, else `compileall` syntax pass |
| Go | `go.mod` | `go build ./...`, `go test ./...` if tests exist |
| Rust | `Cargo.toml` | `cargo build`, `cargo test` if tests exist |

The response's `build` object reports `status`
(`passed` / `failed` / `not_detected` / `not_run` /
`sandbox_unavailable`), the stack, the command list's output
**tail**, whether a fix round ran, and the **sandbox provider and
isolation description** for the build. If the build fails, the agent
gets the output tail and may attempt **one** bounded fix round (one
more LLM call, one validated patch, one rebuild); the second result
is final and is reported as-is.

### Sandboxing — stated honestly

Builds execute **only inside a sandbox boundary** — never in the API
process's own context (this was audit finding C-1; the full
architecture, option comparison and residual risks live in
docs/sandboxed-builds.md):

- **Isolation (default, local provider):** each command runs in
  fresh user/mount/PID/IPC/UTS namespaces with an empty tmpfs
  `/proc` (the API process is not visible in there at all), dropped
  to a dedicated unprivileged uid that is different for every build,
  under rlimits (CPU, address space, process count, file size). If
  user namespaces are unavailable on the host, the fallback is the
  same uid + rlimits without namespaces — the response's
  `isolation` field always states which level actually ran. Two
  stronger providers are built in: a **dedicated build service**
  whose environment contains no platform secrets at all, and **E2B**
  Firecracker microVMs (needs an E2B account key).
- **Fail closed:** if the configured sandbox is unavailable or
  misconfigured, the build reports `sandbox_unavailable` and **no
  code executes** — there is no fallback to running builds in the
  API process.
- **Credentials:** the child environment is a whitelist (PATH, HOME,
  CI, locale, package-tool flags). No AetherMind secrets, no API
  keys, and **no customer GitHub token** are passed to build
  commands, and the workspace copy contains no `.git` — a build
  cannot push to the customer's GitHub because it holds no credential
  and no remote. Platform secrets are additionally unreachable from
  inside the boundary (not in `/proc`, not in any file the sandbox
  uid can read) — a probe test in `tests/unit/test_sandbox.py`
  verifies this on every run.
- **Network:** egress is **not** blocked in the local and service
  providers: install steps need the public package registries (npm,
  PyPI, crates.io, the Go module proxy). There are no platform
  secrets inside the boundary for egress to steal; the residual risk
  (bounded abuse of the host as a network proxy, capped by timeouts
  and resource limits) is stated in docs/sandboxed-builds.md. The
  E2B provider supports egress allowlists.
- **Limits:** hard per-command timeouts (whole process tree killed
  on expiry), the rlimits above, captured output capped per command
  and truncated to a tail for the response, workspace limited to the
  index snapshot (repos are size-capped at ingest), one-off temp
  directory deleted afterwards.

## 4. Safety model

- **By default** the agent never writes to the customer's repository
  or GitHub, never commits, and never pushes; output is **patch
  proposals for human review**, and applying them is the customer's
  own action, in their own environment. It never executes code from
  the repo outside the build step's isolated copy described above.
- **The one exception is the opt-in push-back** (next section),
  authorised by Samuel on 2026-12-04: a per-run checkbox, default
  off. Even then the agent can only create a new branch and open a
  pull request — never push to the default branch, never force-push,
  never merge.

## 4a. Push-back to GitHub (opt-in pull requests)

`POST /v1/agent/run` accepts `push_to_github: true` (default
`false`; the dashboard's Agent form has the matching checkbox, also
default off). When — and only when — it is set:

- **Eligibility:** the repo must have been ingested through the
  caller's own GitHub Connect connection (registry rows carry
  `source: "github"`; public-URL ingests are `source: "public"` and
  are refused with `push.status = "not_eligible"`), the run must use
  one of the account's own API keys, GitHub must currently be
  connected, and the run must have produced a valid patch set
  (otherwise `push.status = "no_patch"` — a discarded/invalid patch
  is never pushed).
- **Mechanics** (`apps/api/core/github_push.py`): after the review
  step, the final (post-fix-round) file contents are committed via
  the GitHub git-data API to a **new branch**
  `aethermind/agent-<run_id>` created from the default branch, and a
  pull request is opened against the default branch. The PR body
  carries the plan, per-file explanations, the self-review notes and
  the build outcome — stated honestly, including "build failed" with
  the log tail when it failed. Only files the validated patches
  actually change are committed.
- **Rails:** no direct pushes to the default branch, no force-push
  (ref updates are created/`force: false`), no auto-merge, exactly
  one push attempt per run. A GitHub refusal (token lacks write
  access, an organisation has not approved the Connect OAuth app,
  branch protection) comes back as `push.status = "failed"` with the
  reason — the run itself still succeeds and returns its patches.
- **Credentials & audit:** the write uses the stored Connect token
  via the API Authorization header only — no clone is made, so the
  token never touches a git remote, URL, argv or disk, and it never
  appears in responses, logs or the PR body. Every attempt is
  audit-logged (structured log + an `agent_push_log` row: user,
  repo, branch, PR URL, outcome).
- **Isolation:** the repo lookup is keyed by the caller's API-key
  identity in the same per-customer store as search — an unknown or
  foreign `repo_id` is a plain 404.
- The agent only ever sees indexed content (secret-bearing files are
  excluded by the indexer), and only the external model the customer
  already opted into by using generation-backed features: agent runs
  always use the configured external provider (there is no local-model
  agent mode), which the endpoint states via its 503 when no provider
  is configured.

## 5. GitHub connection (private repos)

The dashboard's **GitHub** section connects a customer's GitHub
account (OAuth, `repo` scope — a separate app from social login;
docs/private-repos.md records the design — the feature has since
shipped, including opt-in push-back). Connected customers can
list their GitHub repos and ingest any of them — including private
repos — into the same isolated bucket as public ingestion, after
which search and the agent work on them unchanged. The token is
stored server-side only, encrypted at rest, never returned to the
frontend, passed to git via environment (never argv/URL), and
deleted and revoked at GitHub on disconnect.

## 6. Using it

Dashboard: sign in → activate one of your API keys in the browser →
**Agent** section → pick the repo, describe the task, run. Results
show the plan, per-file diffs with copy buttons, review notes, build
status and log tail. To also get a pull request: ingest the repo via
**GitHub Connect** (above), tick **"Push result to GitHub as a pull
request"** on the run, and the result shows the PR link (or the
reason no PR was created).

API:

```bash
curl -X POST https://aethermind-api-5xm2.onrender.com/v1/agent/run \
  -H "X-API-Key: $AETHERMIND_KEY" \
  -H "Content-Type: application/json" \
  -d '{"repo_id": "YOUR_REPO_ID",
       "task": "add input validation to the signup handler",
       "max_steps": 5, "build": true}'
```

Errors: `401` no/invalid key · `404` repo not found for this key ·
`429` monthly generation quota exhausted (body carries the quota
detail) · `503` agent disabled or no external provider configured ·
`502` the provider failed during planning.

---

## 7. Legacy status (Phase 1, Technical Spec V3 §7/S7)

`POST /v1/agent/run` is the **legacy** agent surface. It is preserved
unchanged — same request/response contracts, same fused
plan-and-execute behaviour — while the new lifecycle lands beside it:

- The Phase 1 lifecycle (projects → sessions → tasks → persisted,
  versioned plans → action-bound approvals → broker-gated execution)
  lives under `/v1/projects`, `/v1/sessions`, `/v1/tasks` and
  `/v1/approvals`, with the engine in `packages/agent_engine/`.
- Known legacy deviations from the Spec V2 controlled-autonomy model
  persist here deliberately during Phase 1 (risk R3): the build step
  runs by default (`build: true`) without a human approval, and
  push-back consent is the pre-run `push_to_github` boolean rather
  than an action-bound approval. In the new lifecycle both are
  approval-gated (P2/P3) and the boolean does not exist.
- New work should use the task lifecycle; the legacy endpoint remains
  for existing integrations and is covered by regression tests that
  lock its current behaviour in.

## 8. Phase 2 — real coding capabilities

The task lifecycle now modifies code, under the same approval engine:

- **Managed workspaces.** An approved `apply-patch` materialises the
  ingested snapshot as a per-task workspace under the API's workspace
  area (`task_workspaces/<owner>/<task_id>/`) — never the user's live
  tree — and applies exactly the approved FileChange set to it:
  hash-verified against the snapshot, all-or-nothing, with the real
  resulting diff recorded on each change (`applied_diff`).
- **Engineering Checkpoints.** Before every apply, the workspace tree
  is snapshotted with a SHA-256 manifest (`checkpoint.created` in the
  audit log). `GET /v1/tasks/{id}/checkpoints` lists them;
  `GET …/checkpoints/{cid}?compare=1` diffs the live tree against a
  manifest; `POST …/checkpoints/{cid}/restore-request` authors a
  single-action restore plan whose own approval must be granted
  before the executor runs it. Restore is **per-change-set**: only
  the protected change set's files return to their checkpoint
  content — unrelated uncommitted work elsewhere in the tree is
  preserved. AetherMind never uses `git reset --hard` or any
  wholesale destructive reset as a rollback mechanism.
- **Verification + recovery.** After an apply, run-build/run-test
  verify the actual workspace tree through the broker. A failed
  verification records `verification.failed` with two recovery
  paths: ONE fix re-plan (planned with the failure evidence; a
  second is refused) or checkpoint restore. The results view reports
  which path was taken.
- **Debugging Lab.** Tasks created with `kind: "debug"` carry an
  error report as their description. Their plans reproduce first
  (the first run action runs against the unmodified snapshot): if
  the error does not reproduce, nothing is applied and the task
  records `debug.not_reproduced` with the evidence — no root cause
  is asserted for an error that did not occur.
- **Project DNA.** `GET /v1/projects/{id}/dna` returns the project's
  persistent profile (architecture, languages, frameworks,
  dependencies, conventions, known issues, decisions), captured at
  ingest/reindex and refreshed after task execution. Every section
  carries its source and a fact/derived/inferred confidence, and the
  profile is fed to the planner as delimited project-owner data.
