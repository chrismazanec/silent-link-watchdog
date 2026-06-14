---
name: silent-link-watchdog
description: A quiet, self-hosted instrument for watching eSIM balances — legible at a glance, honest under stress.
colors:
  primary: "#2b6fd4"
  primary-strong: "#1f57ab"
  success: "#5cb85c"
  warning: "#e8a13a"
  danger: "#d9534f"
  surface: "Canvas"
  ink: "CanvasText"
  hairline: "#88888844"
  hairline-soft: "#88888833"
typography:
  display:
    fontFamily: "system-ui, sans-serif"
    fontSize: "1.8rem"
    fontWeight: 600
    lineHeight: 1.1
    letterSpacing: "-0.01em"
  headline:
    fontFamily: "system-ui, sans-serif"
    fontSize: "1.3rem"
    fontWeight: 600
    lineHeight: 1.3
  title:
    fontFamily: "system-ui, sans-serif"
    fontSize: "1.05rem"
    fontWeight: 600
    lineHeight: 1.3
  body:
    fontFamily: "system-ui, sans-serif"
    fontSize: "0.9375rem"
    fontWeight: 400
    lineHeight: 1.5
  label:
    fontFamily: "system-ui, sans-serif"
    fontSize: "0.85rem"
    fontWeight: 400
    lineHeight: 1.4
  mono:
    fontFamily: "ui-monospace, SFMono-Regular, Menlo, monospace"
    fontSize: "0.72rem"
    fontWeight: 400
    lineHeight: 1.4
rounded:
  xs: "4px"
  sm: "6px"
  md: "8px"
  lg: "10px"
  full: "999px"
spacing:
  xs: "4px"
  sm: "8px"
  md: "12px"
  lg: "16px"
  xl: "24px"
components:
  button-primary:
    backgroundColor: "{colors.primary}"
    textColor: "#ffffff"
    rounded: "{rounded.sm}"
    padding: "6px 13px"
  button-primary-hover:
    backgroundColor: "{colors.primary-strong}"
    textColor: "#ffffff"
  button-danger:
    backgroundColor: "{colors.danger}"
    textColor: "#ffffff"
    rounded: "{rounded.sm}"
    padding: "6px 13px"
  card:
    backgroundColor: "{colors.surface}"
    rounded: "{rounded.lg}"
    padding: "16px 18px"
  input:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ink}"
    rounded: "{rounded.sm}"
    padding: "6px 8px"
  pill:
    rounded: "{rounded.full}"
    padding: "2px 8px"
---

# Design System: silent-link-watchdog

## 1. Overview

**Creative North Star: "The Quiet Instrument"**

This is the control surface of a watchdog, not a product to be sold. It behaves like a
well-made gauge: the one fact that matters — *is the balance OK?* — is legible in under a
second, the instrument stays calm while everything is fine, and it escalates its visual
weight only as the reading warrants. Nothing on screen is louder than the information it
carries. The interface adopts the host environment rather than imposing a look: it renders
in the operating system's own `Canvas`/`CanvasText` surfaces and `system-ui` type, so it is
native in light mode, native in dark mode, and never fights the OS.

The components themselves are **tactile and confident** — this is where the system has
presence. Primary actions are solid-filled, not ghostly tints; controls have real edges and
respond decisively to interaction. The calm of the system comes from restraint in *layout
and color*, not from timid controls. A confident solid button inside a quiet card is the
whole tension this system holds.

It explicitly rejects four things, carried verbatim from the product's anti-references: the
**SaaS analytics-dashboard cliché** (gradient hero-metric tiles, sidebar + KPI grid), the
**crypto / neon-dark aesthetic** (despite the BTC/Lightning/Monero top-ups — payments are a
quiet utility, never a theme), **enterprise / heavy admin chrome** (dense panels, too many
knobs), and **consumer-cute** styling (mascots, gamification, illustration). When in doubt,
the answer is less.

**Key Characteristics:**
- Single accent, OS-native neutrals — color is a signal, not decoration.
- Flat by default; hairline borders separate, shadows belong only to overlays.
- Glanceable hero number; everything else recedes.
- Status never rides on color alone — text and shape carry it too.
- No build step, one stylesheet, server-rendered. The system stays light on purpose.

## 2. Colors

A single interactive accent over OS-native neutrals, with a three-step functional status
ramp. Hue is reserved for meaning: blue is *interactive / trend*, and green/amber/red are
*state*. Nothing is colored for decoration.

### Primary
- **Instrument Blue** (`#2b6fd4`): The system's one accent — links, the active nav item,
  primary buttons, the balance sparkline, and informational toasts. It means "this is
  interactive" or "this is the trend line," nothing else. *Migration note: the codebase
  currently ships the inherited `#4a90d9` (old-Bootstrap blue); this is the deliberate
  replacement — deeper, distinct from the status hues, and able to carry white text at AA on
  a solid fill.*
- **Instrument Blue Strong** (`#1f57ab`): Hover/active state for primary buttons and pressed
  controls. The accent deepening on press is the only "movement" the color system makes.

### Tertiary (functional status)
- **Status Green** (`#5cb85c`): Healthy / enabled / settled. The "on" pill, success toasts,
  a settled top-up.
- **Status Amber** (`#e8a13a`): Warning-tier — `pri-high` alerts, a persisting outage. Notable
  but not critical.
- **Status Red** (`#d9534f`): Critical — `pri-max` alerts, auth errors, dead invoices, the
  danger button, error toasts and inline form errors.

### Neutral
- **Surface** (`Canvas`, system-adaptive): The page and card background. Resolves to the OS's
  own window color — white-ish in light mode, near-black in dark. Never hardcode a hex here.
- **Ink** (`CanvasText`, system-adaptive): All primary text. The OS's own text color; pairs
  with `Surface` at OS-guaranteed contrast.
- **Hairline** (`#88888844`): The 1px border on cards, inputs, buttons, pills, and the
  header rule. A neutral gray at low alpha so it reads correctly on both light and dark.
- **Hairline Soft** (`#88888833`): The even quieter divider — table row separators.

### Named Rules
**The One-Accent Rule.** There is exactly one interactive color: Instrument Blue. If a new
element needs to "stand out" and reaches for a second decorative hue, the answer is no — use
weight, size, or spacing instead. The accent's restraint is what makes it readable as signal.

**The Color-Is-Meaning Rule.** Hue is never decorative. Blue = interactive. Green/amber/red =
state, in that severity order. A colored element with no functional meaning is forbidden.

**The Host-Surface Rule.** Backgrounds and primary text use `Canvas`/`CanvasText`, never a
hardcoded near-white or near-black. The app is whatever the OS is. This is why it looks
correct in dark mode for free — don't break it by hardcoding light surfaces.

## 3. Typography

**Display / Body / Label Font:** `system-ui` (with `sans-serif` fallback)
**Mono Font:** `ui-monospace` (with `SFMono-Regular, Menlo, monospace`) — payment URIs only.

**Character:** One family, the operating system's own UI font, in a small set of weights and
sizes. There is no font pairing and there should not be — the type, like the color, defers to
the host. Hierarchy is built from size and weight alone, which keeps the instrument feeling
native rather than branded.

### Hierarchy
- **Display** (600, 1.8rem, line-height 1.1): The balance figure — `$12.34`. The single
  largest thing on any screen; the number you came to read. Used nowhere else.
- **Headline** (600, 1.3rem): Page title (`h1`) — "Dashboard", "SIMs", "Settings".
- **Title** (600, 1.05rem): Section headings (`h2`) — "Recent alerts".
- **Body** (400, 0.9375rem / 15px, line-height 1.5): Default text, table cells, form values.
  Cap measured prose at 65–75ch.
- **Label** (400, 0.85rem): Form labels and secondary/muted metadata ("last carrier update").
  *See the Muted Rule — do not render this at low opacity over a tinted surface.*
- **Mono** (400, 0.72rem): Payment URIs and copyable technical strings only.

### Named Rules
**The Size-And-Weight Rule.** Hierarchy comes from size and weight, never from a second
typeface or from color. Two weights (400, 600) and a handful of sizes do all the work.

**The Muted Rule.** "Muted" text is a legitimate de-emphasis, but it must still clear 4.5:1
against its actual background. The inherited `opacity: .6` on tinted/translucent surfaces is a
known contrast risk — prefer a resolved lower-contrast ink that still passes AA over stacking
opacity on top of a tint.

## 4. Elevation

Flat by default. Depth is conveyed by **1px hairline borders** (`#88888844`), not by shadow —
cards, inputs, pills, and the header are all separated by hairlines on the flat surface. This
is deliberate and is the opposite of the SaaS-dashboard reflex toward soft drop-shadows on
every tile.

Shadows exist for exactly one job: lifting **transient overlays** off the page so they read as
"floating above." Toasts and the top-up `<dialog>` are the only elevated surfaces.

### Shadow Vocabulary
- **Overlay Lift** (`box-shadow: 0 2px 10px #0004`): Toast notifications — just enough to
  separate a transient message from the content beneath it.
- **Backdrop Scrim** (`background: #0005` on `::backdrop`): The dim behind the top-up dialog.

### Named Rules
**The Flat-By-Default Rule.** Resting surfaces are flat and separated by hairlines. A shadow
on a card, table, or button is forbidden — if you've added one, you've drifted toward the
SaaS-dashboard look. Shadows are reserved for things that genuinely float (toasts, dialogs).

## 5. Components

The character line for every control: **tactile and confident** — solid where it acts, quiet
where it informs.

### Buttons
- **Shape:** Gently rounded (6px), 1px hairline border, inline padding `6px 13px`.
- **Primary:** Solid **Instrument Blue** (`#2b6fd4`) fill with white text — a confident,
  unmistakable affordance. *(The current code uses a faint `#4a90d922` tint; the tactile
  direction is the solid fill.)*
- **Hover / Focus:** Deepens to **Instrument Blue Strong** (`#1f57ab`). Focus must show a
  visible focus ring (`:focus-visible`), not rely on the color shift alone.
- **Danger:** Solid **Status Red** (`#d9534f`) fill, white text — destructive actions only
  (delete a SIM). Same shape as primary.
- **Inline:** `form.inline` keeps small POST actions ("Poll now", "Test ntfy") on one row;
  these may stay lighter-weight than the primary fill.

### Pills (status chips)
- **Style:** Fully rounded (999px), `0.75rem`, 1px hairline border, `2px 8px` padding.
- **State:** `.on` = Status Green tint (enabled/healthy); `.off` = neutral gray tint
  (disabled); `pri-high` = amber text; `pri-max` = red text. **A pill must always carry a
  text label** — the color is reinforcement, never the sole signal.

### Cards / Containers
- **Corner Style:** Rounded (10px).
- **Background:** `Canvas` (host surface).
- **Shadow Strategy:** None — see Flat-By-Default. Separation is the 1px hairline.
- **Border:** 1px **Hairline** (`#88888844`).
- **Internal Padding:** `16px 18px`.

### Inputs / Fields
- **Style:** 1px hairline border, 6px radius, `Canvas` background, `CanvasText` text, full
  width, `6px 8px` padding.
- **Focus:** Must add a visible focus indicator (the inherited styles lean on the UA default;
  a deliberate ring is preferred).
- **Error:** Inline error text in **Status Red** (`#d9534f`), shown adjacent to the field.

### Navigation
- **Style:** A single top header bar with a hairline bottom border. The brand wordmark, then
  text links (Dashboard / SIMs / Settings), a spacer, then the signed-in identity + Logout.
- **States:** Links sit at `opacity: .75`; hover and the active route go to full opacity. The
  active item is the current page — there is no separate accent underline.
- **Mobile:** Single row, wraps naturally; no hamburger.

### Top-up Dialog (signature component)
The one rich interaction. A native `<dialog>` (10px radius, hairline border, `Canvas`, width
`min(400px, 92vw)`, `#0005` backdrop scrim) with two views: an amount form, then an invoice
view with payment-method tabs (Lightning / Bitcoin / Monero / Altcoins), a QR in a fixed
200×200 white frame, a copyable URI, and a 30s status poll. It must stay a *quiet utility* —
no neon, no crypto-app theming. The white QR frame is functional (scannability), not a style.

## 6. Do's and Don'ts

### Do:
- **Do** keep exactly one interactive accent (**Instrument Blue `#2b6fd4`**). Differentiate
  everything else with weight, size, and spacing.
- **Do** use `Canvas` / `CanvasText` for surfaces and primary text so light/dark follow the OS.
- **Do** make the balance figure the single largest element on its screen (Display, 1.8rem 600).
- **Do** pair every status color with a text label or shape — pills always carry words.
- **Do** separate resting surfaces with 1px hairlines (`#88888844`); reserve shadows for
  toasts and the dialog.
- **Do** give primary buttons a solid fill and a deepened hover — confident, tactile controls.
- **Do** add a `prefers-reduced-motion` alternative for the toast slide-in, the dialog, and any
  reveal (the current code animates unconditionally — fix this).
- **Do** keep muted text above 4.5:1 against its real background (see The Muted Rule).

### Don't:
- **Don't** build the **SaaS analytics-dashboard cliché**: no gradient hero-metric tiles, no
  sidebar + KPI grid, no soft drop-shadow on every card.
- **Don't** drift toward the **crypto / neon-dark aesthetic** in the top-up flow — no neon, no
  glowing gradients, no "web3" theming. Payments are a quiet utility.
- **Don't** add **enterprise / heavy admin** chrome: dense panels, nested panels, walls of knobs.
- **Don't** add **consumer-cute** styling: mascots, gamification, illustration-heavy decoration.
- **Don't** introduce a second decorative hue or a second typeface — the One-Accent and
  Size-And-Weight rules are load-bearing.
- **Don't** hardcode a near-white or near-black background — that breaks dark mode and violates
  The Host-Surface Rule.
- **Don't** convey alert severity by color alone; it must survive grayscale and color blindness.
- **Don't** add a frontend build step or framework. One server-rendered stylesheet is the point.
