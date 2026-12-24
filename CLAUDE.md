# Usher

A single-user coordinator for parallel Claude agent sessions. Usher has to keep improving itself, and is built to: the user directs new features from inside it, and it is to learn from how it is used and suggest features of its own. Keep that in view in what you build and in the docs, the README first. `PLAN.md` is the plan and the v0 spec; `BACKLOG.md` is the ordered list of what to build next; `docs/sdk-notes.md` records how the Agent SDK actually behaves. Build what the user asks for, usually the top entry of `BACKLOG.md`, and nothing beyond it.

## Layout

- `src/usher/config.py`: reads `usher.toml` (see `usher.example.toml`), adds a `[[project]]` table to it for a repo added on the overview or by the usher agent, and sets or takes out a repo's `usher_may_send`.
- `src/usher/db.py`: SQLite, three tables: `projects`, `cards`, `events`.
- `src/usher/ordering.py`: the queue rule, one pure function.
- `src/usher/rules.py`: the permission rules Usher keeps per repo ("Always allow in this repo"), written as Claude Code writes its own: reading them, what they allow, and the rule a card offers. Pure functions; the hub checks them before it raises a permission card.
- `src/usher/cards.py`: the card lifecycle and project status, pure functions.
- `src/usher/agent.py`: the `Agent` and `Session` protocols, and `SdkSession`, which holds one `ClaudeSDKClient` open per project.
- `src/usher/hub.py`: sends messages, stops a session at work (Stop, Esc), turns session events into cards, titles projects, adds repos (to `usher.toml` and the running hub), starts and finishes tasks (sessions in worktrees it makes), keeps which sessions are marked "usher may send" (`grant_send`), and "merge and close" (the session merges; the hub checks it, then finishes the task), recovers after a restart.
- `src/usher/relay.py`: the relay process that holds a session's `claude` so it outlives hub restarts, and the SDK transport the hub reaches it through.
- `src/usher/supervisor.py`: holds the hub's port and runs the hub; on "update" it swaps in a hub at `master`'s latest commit, or goes back to the one that ran if that does not start. Standard library only.
- `src/usher/update.py`: the bar's side of updating: what is new on `master`, and asking the supervisor once nothing is in the middle of anything.
- `src/usher/git.py`: runs git, for the changes view and tasks' worktrees, and reads the branch a repo's own folder has checked out.
- `src/usher/push.py`: the Changes tab's merge and push, and pull requests through `gh`, with a draft from a one-off model call; and "push" in the bar (`PushOffer`): Usher's master, while ahead of its upstream, pushed as it is by the same `merge_and_push`, never brought up to date.
- `src/usher/web.py`, `templates/`, `static/`: a session's page `/projects/<name>` (its conversation, kept up to date while it works, and its card in place when the turn ends; `_focus.html`), which the card page `/` (and `/projects/<name>/card`) also uses for the queue's next card; the overview `/overview`; the changes and file pages; the column beside a card (linked files and its Changes tab); the usher agent's memory page (`/usher/memory`); and the take-over action. Every action (a POST) needs htmx's header and the hub's key (`hub_key`, a file beside the database's relays), which a browser keeps as a cookie from the link the hub prints at its start. htmx polls every 2 seconds, and a session's page through one poll of its own (`session_poll`, `_live.html`), every second while it works, which says what the page shows and gets back only what changed. `static/overview.js` groups and sorts the overview's rows in the page, drags a row to another weight, and keeps the usher agent's chat at its latest message unless you scroll up.
- `src/usher/usher_agent.py`: the usher agent on the overview: its chat, one conversation from day to day until "new chat" (images posted in it included, which it passes on to tasks and proposals), the memory and the state it is given each turn, its tools (weights, focus, "not now", the repos the user asks it to add, the tasks the user asks it to start, the sessions the user asks it to stop, messages to the sessions the user marked "usher may send" (`send_instruction`, `grant_send`, `revoke_send`), reading and filing in Usher's backlog, how Usher was used, the hub's log, its memory (`remember`), its past chats (`recall`, `read_chat`), and proposals the user starts), and `SdkBrain`, its model session, kept from day to day and compacted by the CLI (`COMPACT_WINDOW`), which may also search the web and fetch pages on the public internet, with the user's leave for the day (`asks_for_web`, or their yes to `ask_web`; a PreToolUse hook refuses a search or fetch without it, `permits` checks each fetch's host, and a PostToolUse hook tells the chat of each search and page; once one has run that day, `start_task`, `stop_session`, `send_instruction`, `grant_send`, `add_to_backlog` and `remember` become proposals in a turn whose message does not ask for the web, until the next day or a new chat), and read Usher's main checkout and nothing else on disk.
- `src/usher/memory.py`: the usher agent's memory, a Markdown file beside the database (`usher.memory.md`) that goes with each of its turns: made from the standing note it replaced, edited a passage at a time, and kept short (`LIMIT`).
- `src/usher/recall.py`: the usher agent's search of its past chats: the database's chat and the CLI's transcripts of its sessions (what it read, and compaction's summaries), by words.
- `src/usher/timers.py`: the usher agent's timers (a reminder, or a turn of its own, once or repeating), kept in the database's `timers` table: when one comes due and how it is said. The agent's loop (`UsherAgent.run`, started with the app) fires them, and starts a message the user sent while it answered (a chat row "waiting") once that answer is done.
- `src/usher/usage.py`: how Usher was used over the last days, summed from the events and cards, for the usher agent.
- `src/usher/tokens.py`: where the tokens went: every Claude Code session's use over the last 5 hours and 7 days, read from the CLI's transcripts and weighed by API list prices, and whose each session is, for the page `/tokens` and the usher agent's `tokens` tool.
- `src/usher/hublog.py`: the hub's log, kept in a file too (`hub.log` in the relays' folder for its database), and read for the usher agent.
- `src/usher/backlog.py`: Usher's `BACKLOG.md` as the usher agent reads it, and the entries it files under "Needs a decision", each a commit of its own in the main checkout.
- `src/usher/views.py`: what the pages show: Markdown, permission cards, transcript entries and turns, the branch's changes file by file (listed as a file tree, `file_tree`), and the Ghostty take-over.
- `tests/`: `conftest.py` has the scripted fake agent. `test_live.py` is the one test that uses a real session. `test_browser.py` runs the overview's script in headless Chrome, skipped where Chrome is missing.
- `scripts/demo.py`: a demo hub with made-up projects and a stand-in agent, which takes the README's screenshots (`docs/overview.png`, `docs/card.png`). Run it again after a page changes; `--serve` keeps it running to look around.
- `spike/`: Step 0's throwaway scripts. Not part of the build.

## Commands

- Format: `uv run ruff format .`
- Lint: `uv run ruff check .`
- Type-check: `uv run pyright` (strict)
- Test: `uv run pytest`

`scripts/check.sh` runs all four, and a hook in `.claude/settings.json` runs it after each edit. The live test runs only on request: `uv run pytest -m live`.

## Rules

- No model calls in the test suite. Tests use the scripted agent in `tests/conftest.py`; only the test marked `live` may start a real session.
- Never stop, restart or update the running hub (port 8765): no Ctrl-C, no `scripts/update-hub.sh`, no POST to its `/update`. It hosts the session you are in. The user updates it from its bar.
- A schema change only adds (a table, a column): a failed update goes back to the previous commit on the same database, and that code must still read it.

## Working on Usher from inside Usher

- The running hub runs from a worktree of its own, `../usher-run`, detached at a commit of `master`. The user starts it with `scripts/start-hub.sh`, which moves that worktree to `master` first, reads `usher.toml` and `usher.db` from the main checkout, and runs the hub under the supervisor. So a merge into `master` reaches the running hub only when the user clicks "N new commits · update" in its bar: the supervisor moves the worktree to `master` and starts a new hub on the same port, and sessions run on through it. Never change anything in `usher-run`.
- Each change is a task: a branch and a worktree in `../usher_worktrees/`, made from `master`. Work and commit there. When a change is done and `scripts/check.sh` passes, commit it with a message that says what changed, then say in your reply what to look at.
- Merge into `master` only when the user asks, and never push: the user pushes `master` with "push" in the hub's bar. First merge `master` into the task's branch in its worktree, resolve any conflicts there and run `scripts/check.sh`. Then, in the main checkout, `git merge --no-ff <branch>` with a message like "Merge <branch> into master: <what it does>"; it has nothing left to resolve. Say that "update" in the hub's bar takes it up.
- The `usher` project's own session runs in the main checkout, on `master`. Merges land in that working tree too, so commit what you change there before your turn ends.
- To show the user a file beside your reply, link it with its path in the project, such as `[the backlog](BACKLOG.md)`. The card shows each project file the reply links to in a column on the right, so link only the files they should read.
- `BACKLOG.md` is the working list, and you keep it. What annoys the user in use, and what they want next, they say in a session's chat (`NOTES.md` is retired, and no longer tracked). When they ask you to file something, quote their words with the date, propose where it goes, and let them set the order. The commit that finishes an entry also moves it to Done. The usher agent files entries itself, under "Needs a decision", each a commit on `master` in the main checkout that touches `BACKLOG.md` alone; it files nothing while `BACKLOG.md` has changes not committed there. Commits that change `BACKLOG.md` alone offer no update in the hub's bar.
- To show a page change before it is merged, run a preview hub from the worktree on another port, with a config and database outside the repo: `uv run usher --config /tmp/usher-preview/usher.toml --port 8766`. Its pages show without a key, but to click or send in it, open the key link it prints first (the cookie is per port, so it leaves the running hub's alone). Stop it when done, and delete its relays folder under `~/.cache/usher/relays/` (the one whose `hub.log` is the preview's). Take screenshots with headless Chrome if that helps; `chrome --headless --screenshot` comes out blank for a page that scrolls on load, as the card page does, so capture through Chrome's DevTools port (`Page.captureScreenshot`) instead.
