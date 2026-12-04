# AetherMind launch site

Three self-contained pages: inline CSS, no external assets, no build
step. `index.html` is the launch page (animated aurora design, settled
pricing); `login.html` is the split-screen customer sign-in / registration page and
`dashboard.html` the signed-in account view — both call the production
API at https://aethermind-api-5xm2.onrender.com (see
`docs/customer-accounts.md` for the accounts design). The dashboard
section on `index.html` remains a clearly-labelled sample preview.

## Deploy it (Samuel's step — needs his accounts)

**Render Static Site (recommended, same platform as the demo):**
1. Render dashboard → New → Static Site → connect
   `SamuelEkpo/aethermind-ai-engineering`, branch `production-prep`
   (or whichever branch this folder is merged to).
2. Build command: leave empty. Publish directory: `site`.
3. Create — Render gives a free `onrender.com` URL (static sites are
   free and do not sleep).

**Hugging Face Static Space (free, no PRO needed for static Spaces):**
1. Create a Space with SDK **Static**, name e.g. `aethermind`.
2. Put `index.html` at the Space repo root (plus a README with the
   Spaces frontmatter `sdk: static`) and push — the page is served
   as-is. This keeps AetherMind discoverable on Hugging Face without
   the paid Docker Space plan.

Either host serves the file unchanged; no configuration in the page
depends on the host.
