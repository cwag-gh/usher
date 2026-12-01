#!/usr/bin/env bash
# Format, lint, type-check and test. Run by hand, or by the Claude Code hook in
# .claude/settings.json after each edit. On failure it prints the output to
# stderr and exits 2, which Claude Code shows to the session.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 2

output=$(
  {
    uv run --quiet ruff format --quiet . &&
      uv run --quiet ruff check --quiet . &&
      uv run --quiet pyright &&
      uv run --quiet pytest -q
  } 2>&1
)
status=$?
if [ "$status" -ne 0 ]; then
  echo "$output" >&2
  exit 2
fi
