#!/usr/bin/env bash
# Fails if a git-tracked file contains a secret-shaped string, a private address, or a server path.
# Optional local, gitignored list of exact strings (real domain, hostname, username): .private-denylist
set -uo pipefail
cd "$(dirname "$0")/.."

pat='(/mnt/|/home/[a-z_][a-z0-9_-]*/|/Users/|192\.168\.|(^|[^0-9.])10\.[0-9]+\.[0-9]+\.[0-9]+|172\.(1[6-9]|2[0-9]|3[01])\.|100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.[0-9]+\.[0-9]+|\.ts\.net|BEGIN [A-Z ]*PRIVATE KEY|ghp_[A-Za-z0-9]{20,}|github_pat_|sk-[A-Za-z0-9]{20,}|xox[baprs]-|AKIA[0-9A-Z]{16})'
status=0
files=$(git ls-files | grep -v -e '^scripts/check-no-private.sh$')
if [ -n "$files" ]; then
  hits=$(echo "$files" | xargs grep -nIE "$pat" 2>/dev/null || true)
  if [ -n "$hits" ]; then echo "$hits"; echo "FAIL: private-looking strings above"; status=1; fi
fi
if [ -f .private-denylist ]; then
  while IFS= read -r word; do
    [ -z "$word" ] && continue
    hits=$(echo "$files" | xargs grep -nIiF -- "$word" 2>/dev/null || true)
    if [ -n "$hits" ]; then echo "$hits"; echo "FAIL: denylisted string"; status=1; fi
  done < .private-denylist
fi
[ $status -eq 0 ] && echo "check-no-private: clean"
exit $status
