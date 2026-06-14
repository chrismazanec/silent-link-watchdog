# Product

## Register

product

## Users

Self-hosting, privacy-conscious technical users — homelab operators, people running
silent.link eSIMs for travel or privacy who already deploy their own services
(Docker, Kubernetes, OIDC). They reach this UI deliberately, on desktop or phone,
to answer one of a few questions: *Is my SIM about to run dry? Did something just
burn my balance? Is the watchdog itself healthy?* They are comfortable with tokens,
secrets, and self-hosting, and they value tools that respect their privacy and don't
get in the way. They visit infrequently and want the answer fast when they do.

## Product Purpose

silent-link-watchdog watches the balance of one or more silent.link eSIMs and alerts
the owner — via ntfy push and/or webhook — before the balance runs low or when it
drops fast. The web UI is the control surface for that watchdog: a glanceable
dashboard (current balance, sparkline trend, recent alerts), SIM management,
runtime-editable notification/threshold settings, and an in-app top-up flow
(BTC / Lightning / Monero). Success is the user trusting it enough to stop checking
manually — the UI's job is to make the current state legible in seconds and to make
configuration changes safe and obvious. It is single-tenant and self-hosted by design;
it never custodies anyone else's credentials.

## Brand Personality

Quietly excellent, trustworthy, calm. Three words: **discreet, precise, unobtrusive.**
The voice is plain and direct — it states facts (balances, thresholds, failures)
without alarm-mongering or marketing gloss, and it earns trust by being explicit about
what it does and does not do with credentials. It should feel like a well-made
instrument: legible at a glance, honest under stress (clear failure and recovery
states), and never louder than the information warrants. The privacy posture is part
of the personality, not a footnote — the UI visibly never leaks tokens.

## Anti-references

- **SaaS analytics-dashboard cliché** — no gradient hero-metric tiles, no sidebar +
  KPI-grid template, no generic startup-dashboard chrome.
- **Crypto / neon-dark aesthetic** — despite BTC/LN/XMR top-ups, avoid neon-on-black,
  glowing gradients, and "web3 app" styling. Payments are a quiet utility, not a theme.
- **Enterprise / heavy admin** — no dense, cluttered control panels, nested panels, or
  too-many-knobs chrome. Settings stay calm and scannable.
- **Consumer-cute** — no mascots, gamification, or illustration-heavy playful styling.

## Design Principles

1. **Glanceable truth.** The most important fact (is the balance OK?) is legible in
   under a second. Status is never carried by color alone — pair it with text, shape,
   or icon so it survives color blindness and grayscale.
2. **Calm under stress.** Failure, outage, auth-error, and recovery states are
   first-class and clearly distinguished from healthy states — informative, not
   alarmist. The UI escalates visual weight only as the situation warrants.
3. **Privacy made visible.** The interface demonstrates its security posture (tokens
   never shown, top-ups keyed on IMSI, no token in any link) rather than just claiming
   it. Trust is designed in.
4. **Stay light.** Honor the no-build, server-rendered, single-stylesheet ethos.
   Improve hierarchy, spacing, and legibility without adding a frontend toolchain or
   visual noise. Refined-minimal, never flashy.
5. **Respect the host environment.** Follow the user's OS (light/dark via
   `prefers-color-scheme`, reduced motion) instead of imposing a look. The tool adapts
   to them.

## Accessibility & Inclusion

Target **WCAG 2.1 AA**. Body text ≥4.5:1 against its background; large/bold text ≥3:1;
placeholder text held to the same 4.5:1. Continue honoring `prefers-color-scheme`
(light/dark already supported) and add a `prefers-reduced-motion` alternative for every
animation (toasts, modal, any reveal). Status and alert severity must be conveyed by
text/shape/icon in addition to color, never by color alone. All interactive controls
keyboard-reachable with visible focus; the top-up `<dialog>` traps and restores focus
correctly.
