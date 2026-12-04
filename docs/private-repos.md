# Private repository ingestion — design assessment (not shipped)

Status: **assessed and designed; deliberately not shipped in the
final-stage pass.** Public-repo ingestion
(`POST /v1/repos/ingest`) is unaffected by anything here.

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
