#!/usr/bin/env bash
# Runs on the server. Switches to the images built from one commit and goes back
# to the previous ones if they don't become healthy.
#
#   ./deploy.sh <full commit SHA>
#
# GitHub Actions reaches it through a forced SSH command, so the commit arrives
# in SSH_ORIGINAL_COMMAND and is the only thing the deploy key can choose.
set -euo pipefail

cd "$(dirname "$(readlink -f "$0")")"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"

tag="${SSH_ORIGINAL_COMMAND:-${1:-}}"
if [[ ! $tag =~ ^[0-9a-f]{40}$ ]]; then
  echo "expected a full commit SHA" >&2
  exit 2
fi

exec 9>.deploy.lock
flock 9

previous="$(cat .deployed 2>/dev/null || true)"

start() {
  IMAGE_TAG="$1" docker compose up -d --no-build --wait --wait-timeout 180
}

IMAGE_TAG="$tag" docker compose pull --quiet

if ! start "$tag"; then
  IMAGE_TAG="$tag" docker compose logs --tail 50 >&2 || true
  if [[ -n $previous ]]; then
    echo "deploy failed, going back to $previous" >&2
    start "$previous"
  fi
  exit 1
fi

echo "$tag" > .deployed
echo "deployed $tag"

# Keep this version and the previous one.
docker images --format '{{.Repository}}:{{.Tag}}' \
  | grep -E '/guitar-buddy-(backend|web):[0-9a-f]{40}$' \
  | grep -vE ":(${tag}|${previous:-$tag})$" \
  | xargs -r docker rmi >/dev/null || true
