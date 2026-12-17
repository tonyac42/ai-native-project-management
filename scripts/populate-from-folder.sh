#!/usr/bin/env bash
# Populate the running app's store from a folder of ticket files, read-only.
#   scripts/populate-from-folder.sh <tickets-dir> [project-map.yaml] [--sample]
# The folder is mounted read-only into a one-off container that shares the app's data volume.
# Run from the repo directory (where docker-compose.yml and .env live).
set -euo pipefail
cd "$(dirname "$0")/.."

TICKETS=$(realpath "${1:?usage: $0 <tickets-dir> [project-map.yaml] [--sample]}")
MAP="${2:-}"
SAMPLE="${3:-}"
[ -d "$TICKETS" ] || { echo "not a directory: $TICKETS" >&2; exit 2; }

# Guard: refuse if the data directory's mount is missing (set PM_STORAGE_MOUNT to enable the check).
if [ -n "${PM_STORAGE_MOUNT:-}" ]; then
  mountpoint -q "$PM_STORAGE_MOUNT" || { echo "storage is not mounted: $PM_STORAGE_MOUNT" >&2; exit 7; }
fi

args=(run --rm --no-deps -v "$TICKETS:/import/tickets:ro")
cmd=(pm import /import/tickets --profile brain --apply --as-human --yes --actor populate-script --json --summary)
if [ -n "$MAP" ] && [ -f "$MAP" ]; then
  args+=(-v "$(realpath "$MAP"):/import/project-map.yaml:ro")
  cmd+=(--project-map /import/project-map.yaml)
fi
docker compose "${args[@]}" pm-app "${cmd[@]}"

if [ "$SAMPLE" = "--sample" ]; then
  docker compose run --rm --no-deps pm-app pm import /app/fixtures/sample-learning.pm-bundle.jsonl \
    --apply --as-human --yes --actor populate-script --json --summary
fi
