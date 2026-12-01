# Usher

A single-user coordinator for parallel Claude agent sessions. `PLAN.md` is the plan; `docs/sdk-notes.md` records how the Agent SDK actually behaves. Build only what the plan's v0 spec lists; the backlog is not a to-do list.

## Layout

- `src/usher/config.py`: reads `usher.toml` (see `usher.example.toml`).
- `src/usher/db.py`: SQLite, three tables: `projects`, `cards`, `events`.
- `src/usher/ordering.py`: the queue rule, one pure function.
- `src/usher/cards.py`: the card lifecycle and project status, pure functions.
- `src/usher/agent.py`: the `Agent` and `Session` protocols, and `SdkSession`, which holds one `ClaudeSDKClient` open per project.
- `src/usher/hub.py`: sends messages, turns session events into cards, recovers after a restart.
- `src/usher/web.py`, `templates/`, `static/`: the focus page `/`, the overview `/overview`, and the transcript and diff pages. htmx polls every 2 seconds.
- `src/usher/views.py`: Markdown, permission cards, transcripts, `git diff`.
- `tests/`: `conftest.py` has the scripted fake agent. `test_live.py` is the one test that uses a real session.
- `spike/`: Step 0's throwaway scripts. Not part of the build.

## Commands

- Format: `uv run ruff format .`
- Lint: `uv run ruff check .`
- Type-check: `uv run pyright` (strict)
- Test: `uv run pytest`

`scripts/check.sh` runs all four, and a hook in `.claude/settings.json` runs it after each edit. The live test runs only on request: `uv run pytest -m live`.

## Rules

- No model calls in the test suite. Tests use the scripted agent in `tests/conftest.py`; only the test marked `live` may start a real session.
- Never restart the hub from a session. Running `uv run usher` inside a session would hand that session's environment to every Usher session and would interrupt the hub you are running in. The user merges and restarts the hub by hand.
