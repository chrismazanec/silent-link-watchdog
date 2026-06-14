# Changelog

All notable changes to this project are documented here, in
[keep-a-changelog](https://keepachangelog.com/) style. Versions are CalVer
(`YYYY.0M[.N]`); GitHub release notes are generated from the matching section.

## [Unreleased]

v2 — OSS hardening: from a personal OIDC-only prototype to something strangers
can run.

### Added
- **In-app top-ups**: create a silent.link top-up invoice (BTC / Lightning /
  Monero) for a SIM straight from the UI and track it to settlement. Keyed on the
  SIM's IMSI — no token is sent and the checkout link carries no credential.
  Adds a `silentlink_topups_total` metric (created/settled/failed).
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

### Changed
- Renamed to **silent-link-watchdog** (matching the repo); image is now
  `ghcr.io/nktrjsk/silent-link-watchdog`. Kubernetes object names are unchanged.
- `AUTH_DISABLED=1` still works but is deprecated in favor of `AUTH_MODE=none`.

## [2026.06] — baseline

v1 personal prototype: adaptive polling, low-balance ladder, spike/outage/expiry
alerts, daily summary, ntfy push, OIDC-gated dashboard, Prometheus metrics,
single-manifest k8s deploy.
