#!/usr/bin/env bash
# Check or apply an import from a folder of ticket files, read-only.
#   scripts/populate-from-folder.sh <tickets-dir> [--apply] [--allow-new-projects] [--stage]
# Without --apply this is a dry run: it prints what would change and writes nothing. --stage saves the plan so a person can
# review and apply it in the web UI. The folder is mounted read-only into a one-off container that shares the app's data
# volume. Import rules (aliases, ignores, tombstones) live in the data directory; see: pm rules --help.
# Sample data is never loaded here; use: pm sample load --as-human --yes
# Run from the repo directory (where docker-compose.yml and .env live).
set -euo pipefail
cd "$(dirname "$0")/.."

TICKETS=$(realpath "${1:?usage: $0 <tickets-dir> [--apply] [--allow-new-projects] [--stage]}")
shift
[ -d "$TICKETS" ] || { echo "not a directory: $TICKETS" >&2; exit 2; }

# Guard: refuse if the data directory's mount is missing (set PM_STORAGE_MOUNT to enable the check).
if [ -n "${PM_STORAGE_MOUNT:-}" ]; then
  mountpoint -q "$PM_STORAGE_MOUNT" || { echo "storage is not mounted: $PM_STORAGE_MOUNT" >&2; exit 7; }
fi

# The container has no git, so the branch and commit are read here on the host (read-only) and passed in.
branch=$(git -C "$TICKETS" rev-parse --abbrev-ref HEAD 2>/dev/null || true)
commit=$(git -C "$TICKETS" rev-parse --short HEAD 2>/dev/null || true)

extra=()
for arg in "$@"; do
  case "$arg" in
    --apply) extra+=(--apply --as-human --yes --actor populate-script) ;;
    --allow-new-projects|--stage) extra+=("$arg") ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

docker compose run --rm --no-deps -e PM_SOURCE_BRANCH="$branch" -e PM_SOURCE_COMMIT="$commit" \
  -v "$TICKETS:/import/tickets:ro" pm-app pm import /import/tickets --profile brain "${extra[@]}"
