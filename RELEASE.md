# Release — silent-link-watchdog

- **Layer**: L1 — free public users (public repo, installable via Helm/compose)
- **Versioning**: CalVer (`YYYY.0M`, patch `YYYY.0M.N`) — end-user app, not a depended-on API
- **Staleness cap**: 3 weeks (ship what's on `main` even if no milestone is done)
- **Release command**: `./release.sh` (`./release.sh --dry-run` for gates + version preview).
  Pushing the tag also triggers `.github/workflows/release.yml`: multi-arch image to ghcr +
  GitHub Release from the CHANGELOG section.
- **Deploy target / rollback**: home k8s, image `ghcr.io/nktrjsk/silent-link-watchdog`.
  Rollback: `kubectl -n silentlink rollout undo deployment/silentlink-monitor`
  (or `set image ... app=<previous-tag>`). Previous image tags stay in ghcr.
  Releases cut before the v2 rename live in the old `silentlink-monitor` ghcr package.
- **Announce channels**: GitHub release notes (generated from `CHANGELOG.md`)

## Cycle (L1)

Trigger → **gate (CI green + full smoke list below — a failed item blocks; fix or
descope, never waive)** → cut (CHANGELOG entry + bump + annotated tag) → ship
(`release.sh`; CI publishes the multi-arch image + GitHub Release) → verify golden
path on prod → **listen 24h** (GitHub issues + own usage) before starting new work.

## Smoke list (run on a prod-like build before tagging; golden path again on prod)

1. **Dashboard loads auth-gated and a SIM's current balance + sparkline render**  ← golden path
2. Fresh **password-mode login**: `AUTH_MODE=password` redirects `/` → `/login`,
   wrong password is rejected, correct password lands on the dashboard
3. **Poll-now** triggers a fresh data point (balance/timestamp updates)
4. **Test-notify** delivers to every configured backend (ntfy and/or webhook) and
   the payload contains no token material
5. Mock alert ladder: `uv run python -m app --mock` → drain fires the low-balance
   ladder + spike alert
6. **Top-up**: a SIM's *Top up* → amount → invoice page renders a checkout link
   (no token in the page); the status poll reflects the invoice state
7. `docker compose -f deploy/compose/docker-compose.yml config` validates and
   `helm template deploy/helm/silent-link-watchdog` renders (CI also gates these)
8. `/healthz` returns 200 and `/metrics` exposes the gauges (in-cluster)

## Launch checklist (first public release — complete before announcing anywhere)

- [ ] Name and domain settled; deploy target chosen and rollback verified to actually work
- [x] License chosen (MIT, in repo)
- [ ] Privacy posture written down (README Security section covers tokens; add one line on
      what the app itself stores/sends)
- [ ] Install/onboarding path (compose quickstart) tested by someone who isn't you
- [ ] Error reporting: decide explicitly (k8s logs + /metrics may be the answer — write it down)
- [ ] "Good enough" bar defined as a finite checklist — launch when it's empty
- [ ] Soft-launch first: one small community (e.g. a privacy/self-hosting forum thread)
      before any broad announcement
