# Sandboxed builds — architecture (audit finding C-1)

The coding agent's build step executes **customer code**: install
scripts and build/test commands from a repository the customer asked
the agent to patch. That code is untrusted by definition. This document
describes the boundary it now runs inside, why that boundary was
chosen, what it does *not* guarantee, and how to strengthen it further.

## The problem (C-1, Critical)

Before this change, `build_runner` ran build commands with
`subprocess.Popen` as the **API process's own OS user**. The child
environment was whitelisted, but that did not close the real holes:

- same uid ⇒ the build could read `/proc/<api-pid>/environ` and
  recover `SECRET_KEY`, `DATABASE_URL`, `REDIS_URL`, the OpenRouter
  key, and every other service secret;
- same filesystem view ⇒ it could read other customers' cloned
  workspaces;
- unrestricted egress ⇒ it could send whatever it found anywhere;
- no CPU/memory/process limits ⇒ a fork bomb or miner ran until the
  command timeout, at the platform's expense.

The only gate was a free, self-serve trial account. Current practice
for agent/customer code is unambiguous: never run it in the host
process's context — use a fresh hardened sandbox, fail closed, keep
secrets out of the boundary (OWASP agentic Top 10, ASI05 "unexpected
code execution").

## Architecture

```
POST /v1/agent/run ──► agent loop ──► build_runner.run_build(files)
                                            │  detect stack, plan commands
                                            ▼
                              sandbox.provider_from_settings()
                          ┌──────────────┬───────────────┬──────────────┐
                          │ local        │ service       │ e2b          │
                          │ (default)    │ (strongest    │ (microVM;    │
                          │              │  deployable)  │  needs acct) │
                          └──────────────┴───────────────┴──────────────┘
                                            │
                              fail closed: provider unavailable
                              ⇒ status "sandbox_unavailable",
                                NO code executes anywhere
```

Code: `apps/api/core/build_runner.py` (detection + command plans),
`apps/api/core/sandbox.py` (providers), `apps/api/core/_sandbox_launch.py`
(local confinement trampoline), `apps/build_service/` (dedicated
service). The agent loop's contract is unchanged: same command plan,
same one-bounded-fix-round behaviour, same outcome shape — plus the
outcome (and the API response) now names the provider and carries an
honest one-line description of the isolation actually used.

### Provider: local (default — works today, no accounts)

Each command runs through a short-lived **launcher trampoline**
(`_sandbox_launch.py`), a child of the API process that forks the
payload, confines it, and reaps it. The API process itself never
forks customer code. Confinement, strongest first (probed once per
process; the level in force is in every outcome's `isolation` field):

1. **userns mode** — fresh user, mount, PID, IPC and UTS namespaces.
   The trampoline writes the payload's `uid_map`/`gid_map` (raw,
   error-checked writes — a silently unwritten map would defeat the
   privilege drop) so the payload drops to a **dedicated unprivileged
   uid drawn per build from a pool** (60000–64095, each workspace
   `0700` and owned by its build's uid, under a traverse-only parent
   directory — one build cannot read another's files). `/proc` inside
   is a **fresh empty tmpfs**: the API process does not exist in
   there, so `/proc/<api-pid>/environ` cannot be read because there
   is nothing to read. (A real procfs cannot be mounted in a user
   namespace on Docker-style hosts whose `/proc` carries locked
   masked paths; builds do not need `/proc`.) Mounts are private;
   when the namespace init dies, the kernel destroys every process
   in the namespace.
2. **setuid mode** — if user namespaces are unavailable (e.g. a host
   kernel with unprivileged userns disabled): no namespaces, but the
   same dedicated uid, rlimits, and whitelist. Host `/proc` remains
   visible, but the API's `environ` files are owner-only (0600) and
   unreadable from the sandbox uid — the probe test verifies this.
3. **plain mode** — non-root development machines only: rlimits +
   env whitelist, no uid separation. Reported honestly as such;
   never selected on a root-run deployment.

All modes: **rlimits** (CPU seconds = command timeout + 30s grace,
address space `AGENT_BUILD_MEMORY_MB`, process count
`AGENT_BUILD_MAX_PROCESSES`, file size `AGENT_BUILD_MAX_FILE_SIZE_MB`,
1024 open files, no core dumps), the **whitelisted environment**
(PATH, HOME=workspace, CI, locale — no secrets, no tokens), **hard
wall-clock timeouts** with the whole process tree killed on expiry,
and **capped output capture** (1 MiB per command, drained beyond the
cap so a runaway command cannot exhaust API memory).

### Provider: service (strongest deployable option)

`apps/build_service` is a small FastAPI app that exposes
`POST /v1/build` (bearer-token authenticated) and runs builds with the
local provider. Deployed as **its own Render service**, its
environment contains **no platform secrets at all** — only
`BUILD_SERVICE_TOKEN`. That is a stronger guarantee than hiding: the
secrets are absent from the process/host the code runs on, so even a
hypothetical escape from the local sandbox finds no `SECRET_KEY`, no
`DATABASE_URL`, and no other customer's data (the service stores
nothing). The API selects it with `AGENT_BUILD_SANDBOX=service`.

Samuel's steps to enable (no code changes needed): create a second
Render web service from this repo with start command
`uvicorn apps.build_service.main:app --host 0.0.0.0 --port $PORT`,
set only `BUILD_SERVICE_TOKEN` on it, then set
`AGENT_BUILD_SANDBOX=service`, `AGENT_BUILD_SERVICE_URL` (its URL) and
the same `AGENT_BUILD_SERVICE_TOKEN` on the API service. Free-tier
spin-down applies to the build service too: the first build after
idle waits for it to wake (the API-side client budget accounts for
this).

### Provider: e2b (strongest isolation — needs Samuel's account)

E2B runs each build in a **Firecracker microVM with its own kernel** —
the isolation class recommended for genuinely untrusted multi-tenant
code. Implemented behind config (`AGENT_BUILD_SANDBOX=e2b`,
`E2B_API_KEY`, optional `AGENT_BUILD_E2B_TEMPLATE`, default `base`);
the `e2b` Python SDK is an optional dependency
(`pip install 'aethermind[sandbox]'`), imported lazily. Without a key
or the SDK the provider reports unavailable and builds fail closed.
E2B's Hobby tier is free ($0 + a one-time usage credit, no card,
1-hour sandbox limit — a build uses minutes), and its network API
supports egress allow/deny lists by domain/IP/CIDR, which the local
provider cannot do (see residuals). **Samuel's step:** create the E2B
account, generate an API key, and set `E2B_API_KEY` in Render — then
flip `AGENT_BUILD_SANDBOX=e2b`. Nothing else changes.

## Options considered

| Option | Isolation | Egress control | Cost / accounts | Verdict |
|---|---|---|---|---|
| Status quo (in-process) | none — same uid as API | none | — | **Rejected** (C-1) |
| **Local namespaces + uid + rlimits** | namespace + uid separation on the API host | none (open egress, no secrets inside) | $0, none | **Default** — works today on Render free tier |
| **Dedicated build service** | separate process/host env with **no platform secrets**, plus local sandbox inside it | none beyond the sandbox | $0 (second free Render service); Samuel creates the service | **Shipped** — strongest deployable option |
| **E2B** | Firecracker microVM, own kernel | allow/deny by domain/IP/CIDR; can disable internet | Hobby free tier; needs Samuel's account + API key | **Shipped behind config** — upgrade path |
| Modal / Daytona / Fly Machines | container/gVisor or microVM equivalents | varies | all need an account + key; Modal/Daytona bill per second similarly | Not built — E2B covers the microVM tier; a second provider is a small add behind the same interface |
| Docker-in-Docker / privileged container on Render | container | configurable | **not possible**: Render web services are unprivileged containers (no Docker daemon, no `--privileged`) | Rejected — platform constraint |

## Residual risks — stated plainly

- **Network egress is open in the local and service providers.**
  Installs need the public package registries (npm, PyPI, crates.io,
  Go proxy), and neither provider can filter by destination without
  a proxy layer. What egress can still do: abuse the host as a
  network proxy (spam, scanning, crypto mining) for the length of a
  build — bounded by per-command timeouts, CPU/process limits, and
  per-customer generation quotas. What it **cannot** do is steal
  platform secrets: none exist inside the boundary (local: not in
  env, not in `/proc`, not in any file the sandbox uid can read —
  verified by the probe test; service: not on the host at all).
  Closing egress properly means the E2B provider (allowlist) or a
  registry-only egress proxy in front of the build service — both
  are documented upgrade paths, not yet built.
- **The local provider shares the API's kernel.** A kernel-level
  exploit from inside a user namespace is a much higher bar than
  reading a file, but it is not the microVM bar. E2B is the answer
  when that bar is required.
- **Uid pool collisions (local):** 4,096 uids for concurrent builds;
  two builds sharing a uid by chance could read each other's
  workspace *if* one could also guess the other's random workspace
  path under the non-listable parent directory. Both conditions are
  required; risk accepted and bounded.
- **Resource ceilings are per command**, not per build: a plan of
  many commands can still consume the sum of their timeouts (the
  agent caps its own LLM calls; total agent-run latency is the
  separate finding M-5).
- **`/proc` is empty, not real**, in userns mode: a rare build tool
  that requires `/proc/self/...` may misbehave. Failures surface as
  ordinary build failures in the log tail — visible, not hidden.

## Proof

`tests/unit/test_sandbox.py` includes the **secret-probe test**: a
malicious project whose build script dumps its environment, scans
every readable `/proc/<pid>/environ`, tries to read a 0600 canary
file belonging to the API's user, and checks its own uid. The build
only passes if the probe finds **nothing**. Fail-closed tests prove
an unavailable sandbox executes nothing (a sentinel-writing build
script leaves no sentinel). Timeout, E2B (fake SDK), remote-service
(fake transport), and build-service HTTP tests cover the rest.

## Configuration reference

| Env var | Default | Meaning |
|---|---|---|
| `AGENT_BUILD_ENABLED` | `true` | Master switch for the build step |
| `AGENT_BUILD_SANDBOX` | `local` | `local` \| `service` \| `e2b` |
| `AGENT_BUILD_TIMEOUT_SECONDS` | `120` | Per build/test command |
| `AGENT_BUILD_INSTALL_TIMEOUT_SECONDS` | `180` | Per install command |
| `AGENT_BUILD_SERVICE_URL` | — | Build service base URL (`service`) |
| `AGENT_BUILD_SERVICE_TOKEN` | — | Bearer token shared with the build service |
| `BUILD_SERVICE_TOKEN` | — | (On the build service itself) the same token; the service's **only** secret |
| `E2B_API_KEY` | — | E2B account key (`e2b`) |
| `AGENT_BUILD_E2B_TEMPLATE` | `base` | E2B template name |
| `AGENT_BUILD_MAX_PROCESSES` | `256` | RLIMIT_NPROC per build |
| `AGENT_BUILD_MAX_FILE_SIZE_MB` | `64` | RLIMIT_FSIZE per build |
| `AGENT_BUILD_MEMORY_MB` | `4096` | RLIMIT_AS per build (0 disables) |

## Upgrade path, in order

1. **Now (default):** local provider — no action needed.
2. **When convenient (Samuel, ~10 min):** stand up the build service
   on Render (steps above) and flip `AGENT_BUILD_SANDBOX=service` —
   secrets leave the build host entirely.
3. **For microVM isolation + egress allowlists (Samuel):** create
   the E2B account, set `E2B_API_KEY`, flip `AGENT_BUILD_SANDBOX=e2b`.
