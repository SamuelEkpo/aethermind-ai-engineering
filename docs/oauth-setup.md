# Social login setup — Google, GitHub, Apple

Status (2026-12-04): the OAuth code is **implemented, tested and live**
for all three providers — authorization-code flow, account
creation/linking by verified email, identity reuse, signed CSRF state.
**Google and GitHub are switched on in production** (their OAuth apps
exist and their env vars are set in Render; `GET /v1/auth/providers`
returns `["google", "github"]` and both buttons show on the login
page). **Apple remains off** — it needs a paid Apple Developer
account. A provider activates only when its OAuth app exists and its
env vars are set; a provider that is off shows **no button at all**
(by design — no dead buttons). The per-provider setup steps below
remain the reference for Apple and for rebuilding the live ones.

How activation works, for every provider:

1. Create the OAuth app in the provider console (steps below) using
   the **exact redirect URI** given.
2. In the **Render dashboard → `aethermind-api` → Environment**, add
   the listed env vars (paste secrets there — never in chat or code).
3. Render redeploys automatically. Check
   `https://aethermind-api-5xm2.onrender.com/v1/auth/providers` — the
   provider appears in the list, and its button appears on
   https://aethermind-site.onrender.com/login.html at the same moment.

---

## 1. Google — "Continue with Google"

Redirect URI (enter exactly):

```
https://aethermind-api-5xm2.onrender.com/v1/auth/oauth/google/callback
```

Steps (Google Cloud Console, https://console.cloud.google.com):

1. Create or select a project (any name, e.g. "AetherMind").
2. **APIs & Services → OAuth consent screen**: choose **External**,
   app name "AetherMind", support email = your email. Scopes needed
   are only `openid`, `email`, `profile` (defaults). While the consent
   screen is in "Testing" mode only listed test users can sign in —
   click **Publish app** so real customers can use it.
3. **APIs & Services → Credentials → Create credentials → OAuth client
   ID**: type **Web application**, name "AetherMind API".
4. Under **Authorized redirect URIs**, add the redirect URI above.
5. Create — Google shows a **Client ID** and **Client secret**.

Env vars to set in Render (`aethermind-api`):

```
GOOGLE_CLIENT_ID=<the client id>
GOOGLE_CLIENT_SECRET=<the client secret>
```

Cost: free. Notes: AetherMind only receives the user's name/email and
a stable Google subject id; sign-in links to an existing AetherMind
account only when Google reports the email as verified.

## 2. GitHub — "Continue with GitHub"

Authorization callback URL (enter exactly):

```
https://aethermind-api-5xm2.onrender.com/v1/auth/oauth/github/callback
```

Steps (GitHub → Settings → Developer settings → OAuth Apps, or
https://github.com/settings/developers):

1. **New OAuth App**: Application name "AetherMind",
   Homepage URL `https://aethermind-site.onrender.com`,
   Authorization callback URL = the URL above.
2. Register application — note the **Client ID**.
3. **Generate a new client secret** and copy it immediately (shown once).

Env vars to set in Render (`aethermind-api`):

```
GITHUB_CLIENT_ID=<the client id>
GITHUB_CLIENT_SECRET=<the client secret>
```

Cost: free. Notes: the app requests `read:user` + `user:email`; the
account links only via the account's **primary, verified** email from
GitHub's emails API — the public profile email is never trusted.

## 3. Apple — "Continue with Apple" (pending Samuel's Apple Developer setup)

Redirect URL (enter exactly):

```
https://aethermind-api-5xm2.onrender.com/v1/auth/oauth/apple/callback
```

Apple is the heavyweight: it requires the **paid Apple Developer
Program ($99/year)** and more moving parts. The AetherMind side is
fully implemented — including Apple's `form_post` callback and the
ES256 client-secret JWT signed per request with the `.p8` key — and
activates the moment all four env vars below are set. Nothing else in
the product depends on it.

Steps (https://developer.apple.com/account):

1. Enroll in the Apple Developer Program (paid) if not enrolled.
2. **Certificates, Identifiers & Profiles → Identifiers**: create an
   **App ID** (e.g. `com.samuelekpo.aethermind`) with **Sign in with
   Apple** enabled.
3. Create a **Services ID** (e.g. `com.samuelekpo.aethermind.web`) —
   this is the OAuth client id. Enable Sign in with Apple on it and
   configure: primary App ID = the one above; **Return URL** = the
   redirect URL above; domain `aethermind-api-5xm2.onrender.com`.
4. **Keys → create a key** with **Sign in with Apple** enabled; note
   the **Key ID** and download the `.p8` file (downloadable **once** —
   keep it safe). Your **Team ID** is on the membership page.

Env vars to set in Render (`aethermind-api`):

```
APPLE_CLIENT_ID=<the Services ID>
APPLE_TEAM_ID=<your 10-character Team ID>
APPLE_KEY_ID=<the key's Key ID>
APPLE_PRIVATE_KEY=<the full contents of the .p8 file, including the
  -----BEGIN PRIVATE KEY----- lines; literal \n escapes are accepted>
```

Notes: Apple only sends the user's email on their **first**
authorization — AetherMind's identity table handles repeat sign-ins.
Users who chose Apple's private relay get a `@privaterelay.appleid.com`
address; it is treated as their account email like any other.

---

## Reference

| Provider | Start URL | Callback (register this) |
|---|---|---|
| Google | `/v1/auth/oauth/google/start` | `https://aethermind-api-5xm2.onrender.com/v1/auth/oauth/google/callback` |
| GitHub | `/v1/auth/oauth/github/start` | `https://aethermind-api-5xm2.onrender.com/v1/auth/oauth/github/callback` |
| Apple | `/v1/auth/oauth/apple/start` | `https://aethermind-api-5xm2.onrender.com/v1/auth/oauth/apple/callback` |

- Optional env overrides if the domains ever change:
  `API_PUBLIC_BASE_URL` (default `https://aethermind-api-5xm2.onrender.com`),
  `SITE_PUBLIC_BASE_URL` (default `https://aethermind-site.onrender.com`).
  If `API_PUBLIC_BASE_URL` changes, the redirect URIs registered in
  every provider console must change to match — they are exact-match.
- Sessions after social sign-in are the same JWT sessions as password
  sign-in; social users get the same API-key, quota and repo system.
- A social-only account has no usable password. To set one, the user
  contacts support for a one-time reset token (the admin-issued flow
  in `docs/customer-accounts.md`).
