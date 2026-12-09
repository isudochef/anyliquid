#!/usr/bin/env bash
# Deploy without cutting off anyone's trade (see app/maintenance.py):
#   1. pause: the live server refuses new trades/closes/withdrawals and gas refills
#   2. wait until no job is running (e.g. someone confirming in their wallet)
#   3. railway up; the new server starts unpaused
# The pause lapses by itself after 15 min, so an aborted deploy doesn't leave it on.
# SERVER_SECRET is read inside the container and never leaves it.
#   usage: scripts/deploy.sh            (from server/)
#          scripts/deploy.sh --resume   (cancel a pause without deploying)
set -euo pipefail
cd "$(dirname "$0")/.."

admin() {   # $1 = 1 (pause) | 0 (resume); prints the server's JSON reply
  local py="import os, urllib.request as u
r = u.Request('http://127.0.0.1:' + os.environ.get('PORT', '8000') + '/api/admin/pause?on=$( [ "$1" = 1 ] && echo true || echo false )',
              method='POST', headers={'x-admin-secret': os.environ['SERVER_SECRET']})
print(u.urlopen(r, timeout=15).read().decode())"
  railway ssh "echo $(printf '%s' "$py" | base64 | tr -d '\n') | base64 -d | python3" 2>/dev/null | grep '^{'
}

if [ "${1:-}" = "--resume" ]; then admin 0; exit; fi

echo "Pausing new trades…"
for i in $(seq 1 60); do                    # up to 10 min for running jobs to finish
  out=$(admin 1)
  if echo "$out" | grep -q '"running":\[\]' && echo "$out" | grep -q '"refill_busy":false'; then
    echo "No jobs running. Deploying."
    railway up --detach
    exit 0
  fi
  echo "  waiting on: $out"
  sleep 10
done
echo "Jobs still running after 10 min; not deploying. Resuming trades." >&2
admin 0 >/dev/null
exit 1
