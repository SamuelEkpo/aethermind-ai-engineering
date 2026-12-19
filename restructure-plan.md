# AetherMind Restructure Plan

## Audit Summary

**Current State**: The working directory `/mnt/sdcard/Download` is not a git repository and contains no existing AetherMind codebase. The directory holds various unrelated files (documents, media, archives). No audit of existing code is possible — this restructuring will be **from scratch**.

**Project Goals**:
- Create a modular monorepo with Next.js + Monaco frontend and Python FastAPI backend
- PostgreSQL database
- Follow Spec V2: AI software engineering agent with controlled autonomy (Plan → Approve → Execute → Verify)
- Implement locked AetherMind visual identity
- No payments integration
- Honor "Available / In development / Planned" feature labeling

---

## Proposed Monorepo Structure

```
aethermind/
├── packages/
│   ├── api/              # Python FastAPI backend
│   ├── web/              # Next.js frontend
│   ├── ui/               # Shared UI components (Monaco-based)
│   ├── db/               # Database migrations & schemas
│   └── core/             # Shared core logic
├── apps/
│   ├── web/              # Next.js application
│   ├── api/              # FastAPI application entrypoint
│   └── desktop/          # (Optional) Electron wrapper
├── infra/
│   ├── docker/           # Docker configuration
│   ├── scripts/          # Deployment & utility scripts
│   └── configs/          # Environment configurations
├── docs/
│   ├── design/           # Design specs and tokens
│   ├── api-reference/    # Generated API docs
│   └── guides/           # User and developer guides
├── tests/
│   ├── unit/
│   ├── integration/
│   └── e2e/
└── .github/
    └── workflows/
```

---

## Migration Risks (Low Impact — Greenfield)

Since this is a from-scratch restructuring with no existing code, migration risks are minimal. Key considerations:

| Risk | Likelihood | Impact | Mitigation |
|------|-----------|--------|------------|
| Missing dependencies | Low | Medium | Use `setup.py` / `package.json` with exact versions |
| Database schema conflicts | Low | Low | Fresh PostgreSQL schema; no existing data |
| Team unfamiliarity with stack | Medium | Medium | Document stack choices; start with simple implementations |
| Visual identity drift | Low | Low | Locked token palette; Figma specs before implementation |

---

## Design System (Locked Identity)

**Color Palette**:
- Navy: `#101B32` (primary, dark theme accent)
- Blue: `#2563EB` (primary action, light theme accent)
- Cyan: `#06B6D4` (secondary, highlights, links)
- Background Light: `#F8FAFC`
- Background Dark: `#0f172a`
- Text Primary: `#1e293b`
- Text Secondary: `#64748b`

**Typography**:
- Inter: UI text, labels, buttons (light + dark optimized)
- Space Grotesk: Headings, display text
- JetBrains Mono: Code blocks, developer-facing output

**Color Usage Rules**:
- Navy `#101B32` — dark mode cards, sidebars, depth
- Blue `#2563EB` — primary buttons, active states, links (light)
- Cyan `#06B6D4` — secondary actions, hover states, success highlights
- Never invent or substitute color values — palette is locked

---

## Feature Status Framework

All features must be labeled with one of three statuses:

- **Available** — shippable, tested, in production
- **In development** — actively being worked on, not yet shippable
- **Planned** — scheduled, not yet started

> ⚠️ Never invent stats, testimonials, or capabilities. All feature claims must map to real code or explicit TODO/FIXME markers.

---

## Phase Plan

### Phase 1: Foundation & Infrastructure
1. Initialize monorepo with pnpm workspaces
2. Set up Python FastAPI boilerplate (`packages/api`)
3. Set up Next.js boilerplate (`packages/web`)
4. Configure PostgreSQL connection & Alembic migrations
5. CI/CD pipeline (GitHub Actions)
6. **Stop**: Wait for user approval before proceeding to Phase 2

### Phase 2: Auth & Identity System
1. Implement light/dark theme toggles
2. Create design token system (navy/blue/cyan)
3. Set up Inter/Space Grotesk/JetBrains Mono fonts
4. Dark Showcase landing page skeleton
5. **Stop**: Wait for user approval before proceeding to Phase 3

### Phase 3: Core Features (Modular)
1. API endpoints (CRUD scaffold)
2. Monaco editor integration for code display/editing
3. User onboarding flow
4. **Stop**: User approval before any deletion/replacement of code

### Phase 4: Polish & Testing
1. Unit tests for API routes
2. E2E tests for critical flows
3. Accessibility review (WCAG AA)
4. Dark mode refinements
5. **Stop**: User approval before release

---

## Branch Strategy

- **`main`**: Production-ready, stable code only
- **`restructure-v3`**: Active development branch (this work)
- Feature branches: `feature/*`, `bugfix/*`, `design/*`
- No direct commits to `main`; all changes merged via PR

---

## Approval Checkpoints

The user must approve **before** these actions:
- Deleting or replacing existing code
- Commits to `main`
- Deployment to production
- Any design implementation that diverges from Figma specs

---

**Next**: Wait for user approval on the plan and structure before proceeding with Phase 1 implementation.