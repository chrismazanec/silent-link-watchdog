# Release — silentlink-monitor

- **Layer**: L0 — personal tool (only you are affected by a bad release)
- **Versioning**: CalVer (`YYYY.0M`, patch `YYYY.0M.N`) — end-user app, not a depended-on API
- **Staleness cap**: 3 weeks (ship what's on `main` even if no milestone is done)
- **Release command**: `./release.sh` (`./release.sh --dry-run` for gates + version preview)
- **Deploy target / rollback**: home k8s, image `ghcr.io/nktrjsk/silentlink-monitor`.
  Rollback: `kubectl -n silentlink rollout undo deployment/silentlink-monitor`
  (or `set image ... app=<previous-tag>`). Previous image tags stay in ghcr.
- **Announce channels**: none (personal tool)

## Cycle (L0)

Trigger → **gate (tests green)** → cut (bump + annotated tag) → ship (build/push image,
`kubectl apply`) → verify golden path on prod. No pre-release exposure, no changelog
ceremony (`git log` is the record), no listen window. `release.sh` runs all of this.

## Smoke list (golden path — run on prod after deploy)
1. **Dashboard loads OIDC-gated and a SIM's current balance + sparkline render**  ← golden path
2. **Poll-now** triggers a fresh data point (balance/timestamp updates)
3. `/healthz` returns 200 and `/metrics` exposes the gauges (in-cluster)

Mock self-check before tagging (optional, catches regressions offline):
`uv run python -m app --mock` → watch the drain fire the low-balance ladder + spike alert.

## Trigger to re-layer → L1

This stays L0 only while it's yours alone. Bump to **L1** (smoke list enforced as a gate,
CHANGELOG → release notes, one-click rollback verified, 24h listen) the moment any of:
real users get a URL, OIDC stops being mandatory, or you announce the (already-public, MIT)
repo. That's the v2 "OSS hardening" line from the design notes.
