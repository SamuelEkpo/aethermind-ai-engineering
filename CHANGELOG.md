# AetherMind Changelog

All notable changes to this project will be documented in this file.

## 0.1.0 — Restructure from Scratch

### Added
- **restructure-plan.md**: Audit and plan document with monorepo structure, migration risks, design system, feature status framework, and phase plan
- **design-spec.md**: Figma-ready design specification with locked AetherMind identity (navy #101B32, blue #2563EB, cyan #06B6D4, Inter/Space Grotesk/JetBrains Mono typography), component specs, and accessibility requirements
- **Monorepo structure**: packages/{api,ui,db,core}, apps/{web,api}, docs/, tests/, .github/workflows/
- **Root package.json**: pnpm workspaces configuration
- **packages/api**: FastAPI boilerplate with pyproject.toml, main.py, and dependencies
- **apps/web**: Next.js 14 boilerplate with tailwind.config.js, next.config.js, and Dark Showcase landing page
- **packages/ui**: Shared UI components library with Button component locked to AetherMind design tokens
- **packages/db**: Database migrations and schemas package skeleton
- **infra/docker-compose.yml**: Docker Compose for db, api, and web services
- **.env.example**: Environment configuration template

### Status
- All features labeled: **Planned** (initial implementation in progress)
- Design tokens: **Locked** — palette and typography cannot be altered
- Payments: **Off** — not implemented
- Branch: **restructure-v3** (pending git initialization)

### Next Steps (User Approval Required)
1. Initialize git repository and create `restructure-v3` branch
2. Approve Phase 1: Foundation & Infrastructure
3. Proceed with implementation phases