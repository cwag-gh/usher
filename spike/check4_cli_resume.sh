#!/usr/bin/env bash
# Noted check: does the terminal CLI resume an SDK session by id?
# Non-interactive proxy (claude -p --resume). The interactive TUI form
# (cd fixture && claude --resume <id>) has to be tried by hand.
# Usage: bash check4_cli_resume.sh <session-id> [dir]
set -euo pipefail
sid="$1"
dir="${2:-$(dirname "$0")/fixture}"
# Run as if from a plain terminal, not from inside a Claude Code session.
for v in $(env | cut -d= -f1 | grep '^CLAUDE'); do unset "$v"; done
cd "$dir"
echo "cwd=$(pwd) claude=$(claude --version)"
claude -p --resume "$sid" --output-format json "Earlier in this conversation I asked you to remember a number. Reply with only that number, or UNKNOWN if you have no record of it."
echo
