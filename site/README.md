# AetherMind launch site

Seven self-contained pages: inline CSS, no external assets, no build
step. `index.html` is the launch page (animated aurora design, settled
pricing); `login.html` is the split-screen customer sign-in /
registration page; `dashboard.html` the signed-in account view; plus
`status.html`, `terms.html`, `privacy.html` and `changelog.html`, and
`favicon.svg`, `robots.txt`, `sitemap.xml`. The pages call the
production API at https://aethermind-api-5xm2.onrender.com (see
`docs/customer-accounts.md` for the accounts design). The dashboard
section on `index.html` remains a clearly-labelled sample preview.

## Deployment

**Live:** the Render Static Site `aethermind-site` serves this folder
from branch `market-sale` (publish directory `site`, no build
command) at https://aethermind-site.onrender.com — pushes to
`market-sale` redeploy it automatically.

**Hugging Face Static Space (free, no PRO needed for static Spaces):**
1. Create a Space with SDK **Static**, name e.g. `aethermind`.
2. Put `index.html` at the Space repo root (plus a README with the
   Spaces frontmatter `sdk: static`) and push — the page is served
   as-is. This keeps AetherMind discoverable on Hugging Face without
   the paid Docker Space plan.

Either host serves the file unchanged; no configuration in the page
depends on the host.
