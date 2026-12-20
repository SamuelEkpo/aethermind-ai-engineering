# Phase 2 — Auth & Identity System Design Spec

**Branch**: `restructure-v3`
**Author**: Claude Code
**Date**: 2026-12-20

> **Stop rule**: Do not implement any auth screen without explicit user approval of this Figma-ready spec. Each screen must be designed, approved, then built.

---

## locked AetherMind Identity

- **Color palette** (strict, unalterable):
  - Navy: `#101B32` — cards, sidebars, depth layers, primary emphasis
  - Blue: `#2563EB` — primary buttons, active states, links
  - Cyan: `#06B6D4` — secondary actions, hover states, focus rings
  - Light bg: `#F8FAFC` — light mode page background
  - Dark bg: `#0f172a` — dark mode page background
  - Text primary: `#1e293b` — body text, default
  - Text secondary: `#64748b` — secondary text, hints
  - Border: `#cbd5e1` — light; `#334155` — dark

- **Typography** (Inter + Space Grotesk + JetBrains Mono):
  - Inter: 400/500/600 weights — UI text, buttons, labels
  - Space Grotesk: 700 weight — headings, hero text
  - JetBrains Mono: 400/500/600 — code blocks, technical output

- **Mode**: System-preferred `color-scheme: light dark` + manual localStorage toggle
- **Focus ring**: 2px solid cyan `#06B6D4` + `outline-offset: 2px`
- **No fake stats, testimonials, or capability logos** — honest labels only

---

## 1. Login Screen

### Purpose
Allow registered users to authenticate and receive a JWT access token. Rate-limited: 10 failed attempts per account/IP in 15 min → HTTP 429.

### Desktop Layout (max-width 1200px)
- Centered card container, max-width 420px
- Above card: AetherMind wordmark (neural-network logo, "#101B32" on light, "#06B6D4" on dark)
- Below wordmark: "Intelligent Engineering. Complete Control." (center-aligned, Space Grotesk 700)
- Form card with:
  - Email field (pre-filled with `data-email` if session remembered)
  - Password field
  - "Forgot password?" link (cyan `#06B6D4`, underlined)
  - Login primary button: navy `#101B32`, white text, full-width
  - Divider text: "Or" centered
  - Register link: navy text, "Create account"
  - Small text: "Rate-limited: 10 attempts per 15 minutes" (hidden until triggered)

### Mobile Layout (max-width 640px)
- Full-width form card, centered
- Vertical stacking of all elements
- Touch-target min 44px for all tappable elements

### Fields
| Field | Type | Label | Helper text | Validation |
|-------|------|-------|-------------|------------|
| email | `email` type | "Email" | "We'll never reveal whether an email exists" | Required, valid email format |
| password | `password` type | "Password" | "Minimum 8 characters" | Required, minlength 8 |

### Validation Rules
- Both fields required
- Invalid email format → "Enter a valid email address"
- Wrong password → generic "Incorrect email or password" (never reveal if email exists)
- Rate-limited (429 after 10 failures/15min) → banner: "Too many login attempts. Try again in {n} seconds."

### Buttons & Links
- **Login**: primary, navy `#101B32`, white text, full-width, disabled while loading
- **Forgot password**: secondary, cyan `#06B6D4`, underlined, opens forgot-password screen
- **Create account**: secondary, navy text, underlined, navigates to register screen

### Error/Success Messages
- **Generic auth error** (top of form, red): "Incorrect email or password" — never reveals email existence
- **Rate-limited banner** (top, yellow): "Too many login attempts. Try again in {n} seconds."
- **Success**: JWT token stored in memory; user navigates to `/auth/me` or dashboard

### Keyboard Focus Order
1. Email field → Tab → Password field → Tab → Login button → Tab → Forgot password link → Tab → Register link

### Accessibility
- Contrast: navy `#101B32` on white ≥ 7:1; blue `#2563EB` on white ≥ 3:1 (large text)
- Focus ring visible on all interactive elements
- Labels associated via `for`/`id`
- Error messages announced via ARIA live region
- Disable auto-fill masking of password field

### Responsive Behaviour
- Desktop: card centered with max 420px, spacing around
- Mobile: card full-width, vertical stack, tap targets ≥ 44px

---

## 2. Register Screen

### Purpose
Allow new users to create an account. Duplicate email → generic "Email already registered" (no enumeration).

### Desktop Layout
- Centered card, max-width 420px
- Above card: AetherMind wordmark
- Form fields in vertical stack
- Terms checkbox: "I agree to the Terms of Service and Privacy Policy"
- Divider: "Or continue with"
- Social auth section: **honest label** — "Google/GitHub sign-in planned — not yet implemented"
- Register button: primary, navy `#101B32`, full-width

### Mobile Layout
- Vertical stack, full-width form card

### Fields
| Field | Type | Label | Helper text | Validation |
|-------|------|-------|-------------|------------|
| email | `email` type | "Email" | "We'll never reveal whether an email exists" | Required, valid email, unique |
| full_name | text | "Full name" | Optional | Max 50 characters |
| password | `password` type | "Password" | "Minimum 8 characters" | Required, minlength 8 |
| password_confirm | `password` type | "Confirm password" | "Passwords must match" | Required, must match password |

### Validation Rules
- All fields required (except full_name)
- Valid email format
- Email must be unique (duplicate → "Email already registered", generic, no enumeration)
- Passwords must match
- Password minlength 8

### Buttons & Links
- **Register**: primary, navy `#101B32`, full-width, disabled while loading
- **Login link**: secondary, navy text, underlined, navigates to login screen
- **Social auth honest label**: "Google/GitHub sign-in planned — not yet implemented" (grayed out, no click action)

### Error/Success Messages
- **Duplicate email**: "Email already registered" (generic, no enumeration of existing users)
- **Password mismatch**: "Passwords must match"
- **Success**: Account created; auto-login or navigate to login with success banner
- **Generic server error**: "An unexpected error occurred" (no stack traces shown to user)

### Keyboard Focus Order
1. Email → Tab → Password → Tab → Confirm password → Tab → Full name (optional) → Tab → Terms checkbox → Tab → Register button → Tab → Social honest label → Tab → Login link

### Accessibility
- Terms checkbox must be operable via keyboard
- Error messages announced via ARIA live region
- Contrast ratios same as login screen

### Responsive Behaviour
- Same as login: desktop card max 420px, mobile full-width vertical stack

---

## 3. Forgot-Password Screen

### Purpose
Allow registered users (or non-registered emails) to request a password-reset link. 202 response regardless of email existence — no enumeration.

### Desktop Layout
- Centered card, max-width 420px
- Above card: AetherMind wordmark
- Form: email field only
- Back to login link
- Send password-reset button: primary, navy `#101B32`, full-width

### Mobile Layout
- Vertical stack, full-width

### Fields
| Field | Type | Label | Helper text | Validation |
|-------|------|-------|-------------|------------|
| email | `email` type | "Email" | "If an account with that email exists, a password reset link has been sent" | Required, valid email format |

### Validation Rules
- Valid email format required
- 202 status returned **regardless** of whether email exists in the system
- Message: "Pending: If an account with that email exists, a password reset link has been sent"

### Buttons & Links
- **Send reset link**: primary, navy `#101B32`, full-width, disabled while loading
- **Back to login**: secondary, navy text, underlined

### Error/Success Messages
- **Success banner** (green/blue): "Pending: If an account with that email exists, a password reset link has been sent"
- **Always shown** — never reveals whether email exists
- **Rate-limited** if abuse detected: 429 with Retry-After header

### Responsive Behaviour
- Same pattern: desktop card, mobile full-width

---

## 4. Reset-Password Screen

### Purpose
Allow user to set a new password using a SHA-256 single-use reset token (expires in 1 hour).

### Desktop Layout
- Centered card, max-width 420px
- Above card: AetherMind wordmark + "Reset your password" headline (Space Grotesk 700)
- Form: new password + confirm password fields
- Back to login link
- Reset password button: primary, navy `#101B32`, full-width

### Mobile Layout
- Vertical stack, full-width

### Fields
| Field | Type | Label | Helper text | Validation |
|-------|------|-------|-------------|------------|
| password | `password` type | "New password" | "Minimum 8 characters" | Required, minlength 8 |
| password_confirm | `password` type | "Confirm new password" | "Passwords must match" | Required, must match new password |

### Validation Rules
- Both fields required
- Password minlength 8
- Passwords must match
- Token validity: SHA-256 hash match, not used, not expired (1-hour expiry)
- Invalid/expired token → "Invalid or expired reset link" (generic, no token details)

### Buttons & Links
- **Reset password**: primary, navy `#101B32`, full-width, disabled while loading
- **Back to login**: secondary, navy text, underlined

### Error/Success Messages
- **Success**: "Your password has been updated. Please log in."
- **Invalid/expired link**: "Invalid or expired reset link" (generic)
- **Already used**: "This reset link has already been used. Request a new one."
- **Rate-limited**: 429 banner if abuse detected

### Responsive Behaviour
- Same pattern

---

## 5. Shared States (Component Library)

### Loading State
- Spinner centered in form card
- Primary button disabled, text "Signing in..." / "Creating account..." / "Sending link..."
- Skeleton placeholders for form fields (optional)

### Validation Error State
- Border: red-500 or border-blue-500 depending on error type
- Error message below field, red-600, small text
- ARIA-invalid on input element
- Focus moves to field with error on form submit

### Generic Auth Error State
- Banner at top of form, red-600
- "Incorrect email or password" / "Email already registered" / "Pending: If an account with that email exists..."
- Role="alert" ARIA role
- Dismissible (× button) with localStorage preference "do not show again" (optional)

### Rate-Limited (429) State
- Full-screen banner overlay, yellow-bg
- "Too many login attempts. Try again in {n} seconds."
- Countdown timer optional
- Dismissible but re-appears on further attempts

### Reset-Link Sent State
- Green/blue banner: "If an account with that email exists, a password reset link has been sent"
- Always shown regardless of email existence

### Expired/Invalid Reset Link State
- Red banner: "Invalid or expired reset link"
- "Request a new link" call to action

### Password Changed State
- Green banner: "Your password has been updated. Please log in."
- Auto-logout or navigate to login screen

---

## 6. Accessibility Checklist (WCAG AA)

| Requirement | Implementation |
|-------------|----------------|
| Contrast 4.5:1 | Navy `#101B32` on white = 7:1; Blue `#2563EB` on white enhanced for normal text |
| Contrast 3:1 | Large text thresholds met |
| Focus ring | 2px solid cyan `#06B6D4` + `outline-offset: 2px` on all interactive elements |
| ARIA labels | All fields labeled; error messages `role="alert"`; success banners `role="status"` |
| Keyboard focus | Logical tab order; skip-to-content link on landing page |
| Error announcement | Live region announces validation errors and auth messages |
| Disable reduced motion | No automatic animations that violate reduced-preference |
| Touch target | Minimum 44px hit area for mobile/tap |
| Color-independent error | Text + icon + border state conveys error, not color alone |

---

## 7. Implementation Priority (per restructure-plan.md)

1. **First**: Create design tokens in CSS/custom properties (exact values above)
2. **Second**: Implement light/dark mode toggle with localStorage persistence
3. **Third**: Build login screen per this spec
4. **Fourth**: Build register, forgot-password, reset-password screens
5. **Fifth**: API integration verified — all endpoints match backend spec
6. **Stop rule**: Do not implement beyond this without explicit user approval

> **Honest labels**: "Google/GitHub sign-in planned — not yet implemented" — no dead buttons, no false capabilities.

---

**Stop**: Save this spec, show git diff and status, then await user approval before any screen implementation begins.