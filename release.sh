#!/usr/bin/env bash
# One-command release for silent-link-watchdog.
# See RELEASE.md for the model. Inspect/debug freely — this is meant to be read.
#
#   ./release.sh            # cut + ship a release
#   ./release.sh --dry-run  # gates + version preview, no build/tag/deploy
#
# Requires: uv, a container engine (docker/podman) logged in to ghcr.io,
# and kubectl pointed at the home cluster.
#
# Known wart: pushing the tag also triggers .github/workflows/release.yml, which
# rebuilds and overwrites the locally-pushed amd64 image with a multi-arch
# manifest. Harmless (same commit), revisit if/when this script delegates to CI.
set -euo pipefail

IMAGE="ghcr.io/nktrjsk/silent-link-watchdog"
NAMESPACE="silentlink"
DEPLOY="silentlink-monitor"
ENGINE="${CONTAINER_ENGINE:-docker}"
DRY_RUN="${1:-}"

cd "$(dirname "$0")"

step() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
die()  { printf '\033[31merror:\033[0m %s\n' "$*" >&2; exit 1; }

# --- Trigger -----------------------------------------------------------------
LAST_TAG="$(git describe --tags --abbrev=0 2>/dev/null || true)"
step "Changes since ${LAST_TAG:-the beginning}"
if [ -n "$LAST_TAG" ]; then
  git log "$LAST_TAG"..HEAD --oneline || true
  [ -z "$(git log "$LAST_TAG"..HEAD --oneline)" ] && die "nothing new since $LAST_TAG — no release to cut"
else
  git log --oneline | head -20
fi

# --- Gate --------------------------------------------------------------------
step "Gate: branch + clean tree + tests"
[ "$(git rev-parse --abbrev-ref HEAD)" = "main" ] || die "not on main"
[ -z "$(git status --porcelain)" ] || die "working tree dirty — commit or stash first"
uv run pytest -q || die "tests failed — gate blocks the release"

# --- Version (CalVer YYYY.0M[.PATCH]) ----------------------------------------
BASE="$(date +%Y.%m)"
if git rev-parse "v${BASE}" >/dev/null 2>&1; then
  N=1; while git rev-parse "v${BASE}.${N}" >/dev/null 2>&1; do N=$((N+1)); done
  VER="${BASE}.${N}"
else
  VER="${BASE}"
fi
step "Version: v${VER}  (image ${IMAGE}:${VER})"

if [ "$DRY_RUN" = "--dry-run" ]; then
  step "Dry run — stopping before build/tag/deploy."; exit 0
fi
read -r -p "Cut and ship v${VER}? [y/N] " ok; [ "$ok" = "y" ] || die "aborted"

# --- Cut: bump version + image tag, commit, annotated tag --------------------
step "Cut: bump pyproject + k8s image, tag"
sed -i.bak -E "s/^version = \".*\"/version = \"${VER}\"/" pyproject.toml && rm pyproject.toml.bak
sed -i.bak -E "s#(image: ${IMAGE//\//\\/}:).*#\1${VER}#" k8s.yaml && rm k8s.yaml.bak
git add pyproject.toml k8s.yaml
git commit -m "release: v${VER}"
git tag -a "v${VER}" -m "v${VER}"

# --- Ship: build, push, deploy -----------------------------------------------
step "Ship: build + push image"
"$ENGINE" build -t "${IMAGE}:${VER}" -t "${IMAGE}:latest" .
"$ENGINE" push "${IMAGE}:${VER}"
"$ENGINE" push "${IMAGE}:latest"

step "Ship: push git + deploy"
git push origin main
git push origin "v${VER}"
kubectl apply -f k8s.yaml
kubectl -n "$NAMESPACE" rollout status "deployment/${DEPLOY}" --timeout=120s

step "Shipped v${VER}."
cat <<EOF

Verify (golden path on prod): open the UI, confirm dashboard loads + a SIM balance
renders, then trigger Poll-now and watch a fresh data point land.

Rollback if it's bad:
  kubectl -n ${NAMESPACE} rollout undo deployment/${DEPLOY}
  # or pin the previous image:
  # kubectl -n ${NAMESPACE} set image deployment/${DEPLOY} app=${IMAGE}:<previous>
EOF
