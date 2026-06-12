# silent.link balance monitor (v1)

A small self-hosted web app that watches the balance of one or more
[silent.link](https://silent.link) eSIMs and pushes [ntfy](https://ntfy.sh)
notifications when the balance runs low or drops fast. Built for a personal home
Kubernetes cluster.

> **v1 scope.** Personal prototype. OIDC is required (or disabled for a trusted
> box). v2 — pluggable auth/notifiers, Helm chart, `.onion` routing — is
> deferred. See `silentlink-balance-api.md` for the reverse-engineered API.

## What it does

- Polls each SIM's balance (adaptive: 15 min baseline, 1 min after a detected
  drop, decaying back).
- **Low-balance ladder** — alerts at $3 / $2 / $1 / $0.50 / $0.25 / $0.10, each
  fires once and re-arms after a top-up.
- **Usage-spike alert** — a drop beyond a threshold within a rolling window,
  above the FX-reconversion noise floor, with a cooldown.
- **Failure handling** — auth failures alert immediately; transient outages
  alert only after they persist, with a recovery message afterward.
- **Daily summary** and a **paid-by expiry** warning.
- Server-rendered dashboard (balance, sparkline, recent alerts), SIM management,
  and a settings page — all OIDC-gated.
- Prometheus `/metrics` and `/healthz`, unauthenticated and cluster-internal.

## Security

The silent.link token is the **only** credential for a SIM — anyone with it can
read its balance. So: tokens are stored as secrets, never logged (only an
8-char fingerprint), and **never** placed in a notification body or as a
click-through link. ntfy topics should be long and unguessable — treat them
like a password.

## Run it locally (mock, no network, no login)

```bash
uv sync
uv run python -m app --mock          # http://localhost:8080
```

`--mock` serves synthetic data and disables OIDC. The mock SIM drains over a few
polls with a scripted spike, so you can watch the alert paths fire.

## Run against the real API

```bash
cp .env.example .env                 # set COOKIE_SECRET + OIDC_*
uv run python -m app                 # then add your SIM token in the UI
```

Configure the ntfy server/topic and thresholds under **Settings**, then add a
SIM (name + token) under **SIMs**.

## Tests

```bash
uv run pytest
```

## Deploy to Kubernetes

1. Build & push the image; set it in `k8s.yaml`.
2. Fill the `Secret` (`COOKIE_SECRET`, `OIDC_*`).
3. `kubectl apply -f k8s.yaml`.
4. Expose `/` via your Ingress. Do **not** expose `/metrics` publicly — scrape
   it in-cluster.

## Configuration

Bootstrap (env / Secret): `DB_PATH`, `PORT`, `HOST`, `COOKIE_SECRET`,
`OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`, `OIDC_SCOPES`,
`AUTH_DISABLED`, `MOCK`. Everything else lives in the database and is edited in
the UI.
