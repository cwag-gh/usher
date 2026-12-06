#!/usr/bin/env bash
# Update the running hub, as "update" in its bar does: once nothing is in the
# middle of anything, it restarts on master's latest commit (or, with nothing
# new, on the same one). Sessions run on through it, and open pages reload by
# themselves. Only a hub started with scripts/start-hub.sh can update.
#
# The hub takes actions only with its key (web.py, hub_key), which this reads
# for the main checkout's usher.toml, as start-hub.sh starts it, and hands
# curl on its input, not its command line.
#
# Usage: scripts/update-hub.sh [port]   (8765 if not given)
set -euo pipefail

port="${1:-8765}"
here="$(cd "$(dirname "$0")" && pwd)"
common="$(git -C "$here" rev-parse --path-format=absolute --git-common-dir)"
main="$(dirname "$common")"
run="${USHER_RUN:-$main-run}"
key="$("$run/.venv/bin/python" -m usher --config "$main/usher.toml" --print-key)" || {
  echo "update-hub: could not read the hub's key for $main/usher.toml." >&2
  exit 1
}
answer="$(printf 'Cookie: usher_key_%s=%s\n' "$port" "$key" |
  curl -fsS -X POST -H "HX-Request: true" -H @- "http://127.0.0.1:$port/update")" || {
  echo "update-hub: no hub answered on port $port, or it refused the key." >&2
  exit 1
}
if [[ "$answer" == *"updating"* ]]; then
  echo "update-hub: the hub on port $port updates as soon as nothing is under way."
else
  echo "update-hub: the hub on port $port cannot update itself: it was not started with" >&2
  echo "update-hub: scripts/start-hub.sh, or its checkout is not a git checkout." >&2
  exit 1
fi
