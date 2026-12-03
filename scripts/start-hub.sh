#!/usr/bin/env bash
# Start the hub from a worktree of its own, at master's latest commit.
#
# The hub runs from `<main checkout>-run`, a worktree beside the main checkout
# detached at a commit, so a merge into master changes nothing the running hub
# reads: not its Python, not its templates or stylesheets. Each start moves that
# worktree to master first, so to take up what was merged, stop the hub with
# Ctrl-C and run this again. Sessions run on in their relays across the restart
# (docs/sdk-notes.md, Step 2 note 8).
#
# The hub reads usher.toml, and so usher.db, from the main checkout. Run this
# from a plain terminal, not inside a Claude Code session. Arguments go to
# usher, such as --port or --verbose; a --config given here wins.
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
common="$(git -C "$here" rev-parse --path-format=absolute --git-common-dir)"
main="$(dirname "$common")"
run="${USHER_RUN:-$main-run}"

# A hub already on the port runs from $run: moving $run to master under it
# would put new templates in front of its old Python. Stop before touching it.
port=8765
args=("$@")
for ((i = 0; i < ${#args[@]}; i++)); do
  case "${args[i]}" in
    --port) port="${args[i + 1]:-$port}" ;;
    --port=*) port="${args[i]#--port=}" ;;
  esac
done
if lsof -nP -iTCP:"$port" -sTCP:LISTEN -t >/dev/null 2>&1; then
  echo "start-hub: something already listens on port $port, probably the hub." >&2
  echo "start-hub: stop it with Ctrl-C first, or choose another port with --port." >&2
  exit 1
fi

if [ ! -e "$run" ]; then
  git -C "$main" worktree add --quiet --detach "$run" master
else
  if [ -n "$(git -C "$run" status --porcelain --untracked-files=no)" ]; then
    echo "start-hub: $run has changes of its own; it should only ever hold master." >&2
    git -C "$run" status --short --untracked-files=no >&2
    exit 1
  fi
  git -C "$run" checkout --quiet --detach master
fi
echo "start-hub: running $(git -C "$run" log -1 --format='%h %s') from $run"

cd "$run"
exec uv run --frozen usher --config "$main/usher.toml" "$@"
