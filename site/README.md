# AetherMind launch page

`index.html` is a single self-contained page: inline CSS, no JavaScript,
no external assets, no build step. It links to the live demo at
https://aethermind-nrys.onrender.com and is honest about current status
(demo live; generation and the production backend are the production
phase — see `docs/production-readiness.md`).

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
