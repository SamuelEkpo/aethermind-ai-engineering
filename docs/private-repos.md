# Private repository ingestion — design assessment

Status: **SHIPPED (2026-12-04) via the OAuth-connect fallback
described below**, at Samuel's direction as part of the coding-agent
build. Public-repo ingestion (`POST /v1/repos/ingest`) is unaffected.

**Update (2026-12-04, later):** at Samuel's explicit direction the
Connect token is now also used for one carefully-railed *write*
operation: when a customer opts in per agent run, the agent commits
its final patches to a **new branch** in a repo that customer
ingested through Connect and opens a **pull request** (see
docs/agent.md §4a and `apps/api/core/github_push.py`). The earlier
"the agent never writes to GitHub" statements in the docs are
superseded by that opt-in flow. The rails: new branch only, never
the default branch, never force-push, never merge, default off,
one attempt per run, failures reported in the run result. The token
handling rules below are unchanged — the write path uses the API
Authorization header only and makes no clone, so the token still
never appears in a URL, argv, disk, any response, or the PR body.

## What shipped

**Connect GitHub** (`apps/api/core/github_connect.py`,
`apps/api/routes/github_connect.py`, dashboard GitHub section): a
dedicated OAuth App flow with `repo` scope — *separate* from the
GitHub social-login app, which still holds no repo access. A
connected customer can list their GitHub repos (name, private/public,
language) and ingest any of them, private included, into the same
per-key isolated registry as public ingestion.

How the credential rules from the original assessment are met:

- the token is stored **server-side only** (user store), is never
  returned by any endpoint after connect, and is deleted on
  disconnect;
- clones receive it via git's `http.extraheader` **environment**
  channel (`GIT_CONFIG_*` env vars — see
  `customer_repos.github_auth_env`): never in the URL, never in argv,
  never written to the registry, database rows (beyond the connection
  record itself), workspace, or index. Clone stderr is never returned
  to the client (already true for public ingestion);
- the clone host is pinned to `github.com` exactly for authenticated
  ingestion, so the token can only ever be sent to GitHub;
- ingestion is doubly scoped: the repo must be visible to *that
  customer's own token* (checked via the GitHub API), and it lands in
  the bucket of *that customer's own API key* (verified against the
  user store in the route);
- restart behaviour: registry rows persist with their index payload,
  so search/agent survive restarts without the token; a re-clone of a
  private repo without a payload would fail (no credential is kept
  for it) and the customer reconnects/re-ingests — the honest outcome
  the original design asked for.

What is still true from the assessment: **GitHub App installation
tokens remain the preferred long-term design** (no stored customer
credential at all, per-repo scoping, 1-hour tokens). The OAuth flow
shipped because an App cannot be registered/tested from this
codebase alone — it needs Samuel to create the App in GitHub
settings. The adversarial test plan below was applied to the OAuth
flow in unit tests (token absent from responses and from the stored
registry URL; foreign-key and foreign-repo rejection), with the
remaining live checks (token absence from production logs/`ps`)
possible only once the OAuth app is configured — see
docs/payments-setup.md §3.

---

## Original assessment (final-stage pass, kept for the record)

Status at the time: **assessed and designed; deliberately not
shipped in the final-stage pass.**

## Why it is not a small change

Public ingestion can treat the URL as the only input. Private
ingestion needs a *credential*, and a credential changes the threat
model of the whole endpoint:

- a token that can clone a repo can usually do more (API access,
  other repos, write scopes) unless it is tightly scoped;
- tokens leak through logs, error messages, subprocess argument
  lists (`ps aux` shows argv), crash reports and persisted state;
- storing a customer's long-lived GitHub PAT server-side would make
  AetherMind a high-value target and a data-protection liability.

Any design that cannot be tested against those failure modes does
not ship. This pass had no test GitHub App / throwaway private repos
with scoped tokens to verify redaction end-to-end, so the feature is
designed here and gated on that test setup.

## Recommended design (when built)

1. **GitHub App installation tokens — preferred.** The customer
   installs the AetherMind GitHub App on selected repos only. The
   server mints an installation token (1-hour lifetime, contents:
   read) per ingest, uses it for the clone, and discards it. No
   customer credential is ever stored; revocation is the customer's
   own GitHub settings.
2. **Per-request token fallback.** `POST /v1/repos/ingest` accepts an
   optional `X-Repo-Token` header, used *only* in memory:
   - passed to git via `GIT_ASKPASS` + environment, never in the URL
     and never in argv;
   - structlog redaction filter on the token value for every log
     call in the ingest path, and clone stderr is never returned to
     the client (already true for public ingestion);
   - never written to the registry, the database, the workspace or
     the index; the persisted registry stores the repo URL with any
     credential material stripped (already enforced for URLs);
   - re-clone on restart (final-stage persistence §1, layer 3) is
     **disabled** for private repos — after a restart the customer
     re-ingests, because the credential is gone by design.
3. **Scope checks.** The clone URL host allowlist stays as-is
   (public-IP resolution checks); the token is only ever sent to the
   URL's own host via the askpass prompt for that host.

## Test plan required before shipping

- throwaway private repo + fine-grained PAT (single repo, read-only)
  and a GitHub App test installation;
- adversarial checks: token absent from logs (grep the full log
  stream), absent from `ps` during clone, absent from DB rows and
  workspace files, wrong-token failure returns no token echo;
- restart behaviour: private repo is *not* restored, and
  `/v1/repos` communicates that honestly.

## Alternatives considered

- **Deploy keys per repo** — workable, but key management per
  customer repo is operationally heavy and still stores a private
  key server-side (encrypted at best). Rejected in favour of (1).
- **Archive upload** (customer uploads a zip/tarball) — no
  credential at all, and a good interim option; needs its own
  zip-slip/path-traversal hardening pass. Candidate for the next
  slice, ahead of token-based cloning.
