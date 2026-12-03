#!/usr/bin/env bash
# Update the running hub, as "update" in its bar does: once nothing is in the
# middle of anything, it restarts on master's latest commit (or, with nothing
# new, on the same one). Sessions run on through it, and open pages reload by
# themselves. Only a hub started with scripts/start-hub.sh can update.
#
# Usage: scripts/update-hub.sh [port]   (8765 if not given)
set -euo pipefail

port="${1:-8765}"
answer="$(curl -fsS -X POST -H "HX-Request: true" "http://127.0.0.1:$port/update")" || {
  echo "update-hub: no hub answered on port $port." >&2
  exit 1
}
if [[ "$answer" == *"updating"* ]]; then
  echo "update-hub: the hub on port $port updates as soon as nothing is under way."
else
  echo "update-hub: the hub on port $port cannot update itself: it was not started with" >&2
  echo "update-hub: scripts/start-hub.sh, or its checkout is not a git checkout." >&2
  exit 1
fi
