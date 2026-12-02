# Usher: Coordinating agentic development and managing developer attention

Usher runs one Claude agent session per project and shows you the one card that needs you: a session that finished its turn, or one asking permission to run something. `/overview` shows everything at once. See `PLAN.md` for the idea and the plan.

## Run it

1. `uv sync`
2. Copy `usher.example.toml` to `usher.toml` and list your projects. Each `path` should be a git repo root.
3. From a plain terminal (not inside a Claude Code session): `uv run usher`
4. Open http://127.0.0.1:8765/overview and send a project an instruction, or start it as a new task. Answer cards at http://127.0.0.1:8765/.

The hub listens on 127.0.0.1 only. Options: `--config PATH`, `--port N`, `--verbose`.

To work on Usher while using it, start the hub with `scripts/start-hub.sh` instead, from the main checkout. It runs the hub from a worktree of its own beside the main checkout, `<main checkout>-run`, detached at `master`'s latest commit, with the main checkout's `usher.toml` and database. A merge into `master` then changes nothing the running hub reads; to take it up, stop the hub with Ctrl-C and run the script again. Sessions run on across the restart. The script passes its arguments on to `usher`.

## How sessions behave

- A session runs in its project's directory and loads that project's `CLAUDE.md`, settings, hooks, skills and permission rules, as Claude Code would there. It also follows your own permission mode: under `auto`, a permission card appears only for commands that match an `ask` rule, so add ask rules for whatever you want to approve yourself.
- Each session stays open while the hub runs, so background commands keep running between turns. When one finishes and the agent says more, that text is added to the project's open card.
- A turn that ends while subagents the session started are still at work raises no card: the overview shows the project as working, with what the agent last said. The card comes when they finish. A message you send meanwhile still gets its answer as a card.
- A card shows the last few turns that led to it above it: your messages, the agent's text and one line per tool call. Project files the reply links to, such as `[the backlog](BACKLOG.md)`, show in a column to its right; drag the bar between them to make either wider (double-click it for half and half). Its "changes" link opens a tab in that column with what the session changed: the branch's commits since it left `main` or `master`, a list of the files changed with lines added and removed, pinned at the top, and each file's diff under it, committed or not, untracked files included. A click on a file opens its diff. A session that runs in a repo's main checkout but edits files in another worktree of it has that worktree's changes shown, with a link back to its own. "git gui", on the card and in the tab, opens git gui on the checkout the changes show. The same changes have a page of their own, and the card links to the full transcript.
- Beside Skip, "for 5 min / 1 hour / 1 day" sets a card aside: it leaves the queue and comes back in its place once the time is up. "stay here" in the card's bar stays on its project: its cards come first, other projects' show once while it works, and one skipped then waits until you "leave". With nothing left, the page says so instead of moving on.
- Keys on a card: ⌘↩ sends the reply, ⌘→ skips the card, ⌘⌫ closes it. ⌘→ and ⌘⌫ leave a reply box with words or images in it alone, so there they still move to the end of the line and delete to its start.
- Paste a screenshot (or drop an image) into a reply or instruction box, as in Claude Code, and it goes with the message. It shows under the box with a × to leave it out. An image bigger than the model reads, 2576 px on the long edge, is shrunk first.
- "take over in Ghostty" on a card opens the session in a new Ghostty window; the command is there to copy for any other terminal. It waits while the project is working, so two programs never drive one session at once. If you continue a session in a terminal, the hub notices before its next message and resumes from where you left off.
- `/overview` has two columns. On the right, one compact row per project or task; its ⋯ opens the weight, links and instruction box. On the left, the usher agent: talk to it about what to work on next ("brief me", "stay on webapp until lunch", "set the webapp cards aside for an hour"). It sees every row and card, reads cards and transcripts when you ask it to judge something, and sets weights, the focus and "not now" itself. A task to start, a message to a session or a task to finish it only proposes, as editable text with a button; nothing reaches a session until you click. Its model is `usher_model` in `usher.toml` (Opus by default); the chat is kept in the database, with a new one each day or on "new chat".
- On `/overview`, a project's name opens its card, or its transcript when no card is waiting. Each project gets a title, a few words a short model call writes from the messages you send, and updates while the work changes.
- "New task" beside Send starts the instruction as a task: a new branch and worktree of the project's repo, in `<repo>_worktrees/` beside its main checkout, with a session of its own and a row of its own. Once the task's work is committed and merged, "finish" on its row removes the worktree and branch.
- Closing a project's last card ends that piece of work. A repo's own row is shown in full only while its session works or has a card; otherwise it leaves the overview while any of its tasks has a row, and is one compact line, its name and "idle", while none has, its instruction box still under ⋯. A task's row leaves the overview; if its work is merged and nothing is uncommitted, its worktree and branch are removed too, otherwise they stay. "old cards" lists every card you've dealt with, newest first, with the title it had then; a click opens the transcript at the turn it came from.
- Restarting the hub leaves sessions running. Each session's `claude` lives in a small relay process of its own, which keeps what `claude` says while no hub is attached; the next hub takes every session up where it is, turns, background agents and shells included, and a permission question asked meanwhile comes again. A relay with no hub for a day ends its session. To end them all at once: `pkill -f usher.relay`. If a session is gone at a start (its relay ended too), a project that was working gets a card saying so; replying resumes it.

## Develop

`scripts/check.sh` runs format, lint, strict type-check and tests (under 3 seconds, no model calls). `uv run pytest -m live` runs the one test that uses a real session.
