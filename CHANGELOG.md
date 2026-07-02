# Changelog

All notable changes to this project are documented here, in
[keep-a-changelog](https://keepachangelog.com/) style. Versions are CalVer
(`YYYY.0M[.N]`); GitHub release notes are generated from the matching section.

## [2026.06]

First public release. v2 — OSS hardening: from a personal OIDC-only prototype to
something strangers can run.

### Added
- **In-app top-ups**: create a silent.link top-up invoice (BTC / Lightning /
  Monero) for a SIM straight from the UI and track it to settlement. Keyed on the
  SIM's IMSI — no token is sent and the checkout link carries no credential.
  Adds a `silentlink_topups_total` metric (created/settled/failed).
- **Optional PostgreSQL backend**: set `DATABASE_URL` to run on Postgres
  (psycopg3 + connection pool, tunable via `PG_POOL_MIN`/`PG_POOL_MAX`); SQLite
  remains the zero-config default and pulls no new dependencies. For pip
  installs, add the `postgres` extra; the Docker image ships the driver.
  Compose gains a `--profile postgres` bundled database, and the Helm chart
  takes `DATABASE_URL` via its Secret (`secrets.DATABASE_URL` or your
  `existingSecret`).
- **Tri-mode auth** (`AUTH_MODE=oidc|password|none`): single shared-password
  login (PBKDF2, `python -m app --hash-password`) and an explicit no-auth mode
  for trusted networks, alongside the existing OIDC flow.
- **Webhook notifier** with fan-out: alerts go to ntfy and/or a webhook URL
  concurrently; Slack and Discord payloads are auto-detected from the URL,
  anything else gets a generic JSON payload (optional bearer token).
- **Tor / .onion routing**: `SILENTLINK_BASE_URL` + `SILENTLINK_PROXY` env vars
  route polling through a SOCKS proxy, e.g. to silent.link's advertised onion
  mirror.
- **Helm chart** (`deploy/helm/silent-link-watchdog`) with optional Tor sidecar,
  ingress, and existing-Secret support.
- **docker-compose example** (`deploy/compose/`) with an optional `tor` profile.
- **GitHub Actions**: CI (tests, helm lint/template, docker build) and a tag-
  triggered release workflow publishing multi-arch images to ghcr + GitHub
  Releases from this changelog.
- `silentlink_notifications_total` metric (per backend/outcome).
- **Notification coalescing**: same-type alerts raised within one poll cycle are
  buffered and flushed as a single combined push per kind, so a multi-SIM event
  no longer fans out into an alert storm.

### Changed
- Renamed to **silent-link-watchdog** (matching the repo); image is now
  `ghcr.io/nktrjsk/silent-link-watchdog`. Kubernetes object names are unchanged.
- `AUTH_DISABLED=1` still works but is deprecated in favor of `AUTH_MODE=none`.
- **Top-up payment-state honesty**: the invoice UI now distinguishes *detected*
  from *confirmed*, surfacing a four-state lifecycle (waiting → confirming →
  paid → dead) with per-method labels (Lightning settles instantly; on-chain
  BTC/XMR show a confirming wait). Status polling continues through `Processing`
  instead of declaring victory early.
- **Accessibility & UI polish**: status is now conveyed by text/shape, not color
  alone (WCAG AA); redundant page headings replaced with screen-reader-only `h1`s
  to preserve the document outline; the "enabled" pill is quieted (only the
  `disabled` exception is flagged); the dashboard status strip is tidied and
  "Test notify" moved to settings.

### Fixed
- **Coalesced alerts are no longer dropped on a delivery failure.** Per-SIM
  fire-once state is committed only after a buffered push is confirmed delivered,
  so a failed flush (e.g. ntfy unreachable) re-fires on the next cycle instead of
  silently swallowing the alert.

## [pre-release] — v1 baseline (never tagged)

v1 personal prototype, retained here for history — never tagged or published:
adaptive polling, low-balance ladder, spike/outage/expiry alerts, daily summary,
ntfy push, OIDC-gated dashboard, Prometheus metrics, single-manifest k8s deploy.
