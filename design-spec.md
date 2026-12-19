# AetherMind Design System — Figma-Ready Spec

## Color Tokens (Locked Palette)

| Token Name | Light Mode | Dark Mode | Usage |
|------------|-----------|-----------|-------|
| `--color-navy` | `#101B32` (on-light-accent) | `#101B32` (on-dark-bg) | Cards, sidebars, depth layers |
| `--color-blue` | `#2563EB` (on-light-bg) | `#2563EB` (on-dark-accent) | Primary buttons, active states, links |
| `--color-cyan` | `#06B6D4` (on-light-bg) | `#06B6D4` (on-dark-accent) | Secondary actions, hover states |
| `--color-bg-light` | `#F8FAFC` | — | Page backgrounds (light) |
| `--color-bg-dark` | — | `#0f172a` | Page backgrounds (dark) |
| `--color-text-primary` | `#1e293b` | `#f1f5f9` | Body text, default |
| `--color-text-secondary` | `#64748b` | `#94a3b8 | | Secondary text, hints |
| `--color-border` | `#cbd5e1` | `#334155 | | Input borders, dividers |

> **Strict**: These values must not be altered or substituted. The palette is locked to preserve AetherMind visual identity.

## Typography Tokens

| Token | Font | Weight | Size | Line Height | Usage |
|-------|------|--------|------|-------------|-------|
| `--font-inter` | Inter | 400/500/600 | — | — | UI text, buttons, labels |
| `--font-space-grotesk` | Space Grotesk | 700 | 2xl/3xl/4xl | — | Headings, hero text |
| `--font-jetbrains-mono` | JetBrains Mono | 400 | — | — | Code blocks, technical output |

**Inter fonts**: `inter.css` or Google Fonts `https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap`
**Space Grotesk**: `https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@700&display=swap`
**JetBrains Mono**: `https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;500;600&display=swap`

## Component Specifications

### 1. Dark Showcase Landing Page

**Frames**:
- `frame-hero` — Full-width hero with navy background (`#101B32`), cyan accent strip
- `frame-card` — Card component with navy sidebar on left, white content area on right
- `frame-nav` — Top navigation bar, translucent dark on light, inverted on dark

**Hero Section**:
- Centered headline in Space Grotesk 4xl (approx. 3rem)
- Subheadline in Inter regular
- Primary CTA button: navy background (`#101B32`), white text, rounded corners
- Secondary CTA: transparent border, navy text
- Background pattern: subtle grid in navy at 3% opacity

**Card Component**:
- Maximum width: 640px
- Padding: 24px interior
- Sidebar: 64px wide, navy `#101B32`, vertical nav links in Inter medium
- Content area: white background, 16px padding
- Section dividers: cyan `#06B6D` 1px line

**Navigation**:
- Light mode: `#f8fafc` background, navy text, hover cyan
- Dark mode: `#0f172a` background, cyan text, hover blue
- Active state: full-width background stripe in blue `#2563EB`

### 2. Component Tokens

| Component | Default | Hover | Active | Disabled |
|-----------|---------|-------|--------|----------|
| Button (primary) | bg-blue `#2563EB`, text-white | bg-blue-dark (shade 10%) | bg-blue-darker (shade 20%) | opacity-50 |
| Button (secondary) | bg-transparent, text-blue `#2563EB` | bg-blue-50 | bg-blue-100 | opacity-50 |
| Input | bg-white, border-gray-300, text-text-primary | bg-gray-50, border-blue-500 | same as hover | bg-gray-100 |
| Card | bg-white (light), bg-navy `#101B32` (dark) | shadow-sm | shadow-md | — |
| Badge | bg-cyan `#06B6D4`, text-white | slightly darker | slightly darker | opacity-40 |

### 3. Dark/Light Mode Transition

- System preference respect: `color-scheme: light dark`
- Manual toggle persists in localStorage
- Color variables swap based on `data-theme="light"` or `data-theme="dark"`
- No CSS variables are shared between themes — each token has explicit light/dark values

### 4. Accessibility (WCAG AA)

- Minimum contrast: 4.5:1 for normal text, 3:1 for large text
- Navy `#101B32` on cyan `#06B6D4`: 3.2:1 (use navy on white/or light gray for body text)
- Blue `#2563EB` on white: 3.0:1 (adequate for large text, enhance for normal)
- Focus ring: 2px solid cyan `#06B6D4` + `outline-offset: 2px`
- Skip links available on landing page

---

## Implementation Priority

1. **First**: Create design tokens in CSS/custom properties (matching exactly the values above)
2. **Second**: Implement light/dark mode toggle with persistence
3. **Third**: Build Dark Showcase landing page frame-by-frame per spec
4. **Fourth**: Component library (buttons, inputs, cards, badges)
5. **Fifth**: API integration with FastAPI backend

> **Stop rule**: Do not implement any screen beyond the Dark Showcase landing page without explicit user approval of the Figma-ready spec above. Each screen must be designed first, approved, then built.

---

**Next**: Wait for user approval on the design spec before proceeding with implementation. The restructure-plan.md and this design spec are the deliverables before any code is written.