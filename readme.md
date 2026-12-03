# Usher

Usher runs several Claude Code sessions side by side and shows you one decision at a time: the next session that needs you, with everything you need to decide. An overview shows every session at once, and an assistant, the usher agent, helps you choose what to work on next. It is a single-user tool that runs on your own machine, serves its pages on 127.0.0.1, and drives sessions through the Claude Agent SDK.

![The overview: the usher agent's chat on the left, one row per project or task on the right](docs/overview.png)

*The overview, with made-up sample projects (see [Screenshots](#screenshots)).*

## The idea

1. **Agentic development runs until a person has to decide.** An agent works until it reaches a point where it needs you, which can come after five minutes or after an afternoon. When you make that decision, everything you need to make it should be right there with the question: the diff, the test results, the sound or image the agent made.
2. **The same holds one level up.** Moving several streams of work forward at once is a task of its own. You should see which streams are waiting on a decision, and have what you need to decide which to work on next.
3. **Switching context wears you down.** So Usher keeps all of it: every conversation, card and change is tracked and saved. And an agent, the usher agent, works as your assistant: it guards your attention and your sanity, and helps you plan your reviewing and development to match.

## How it works

**Projects and tasks.** A project is a git repo you list in `usher.toml`. Each has a Claude Code session that runs in the repo and loads its `CLAUDE.md`, settings, hooks, skills and permission rules, as Claude Code would there. It also follows your own permission mode: under `auto`, a permission card appears only for commands that match an `ask` rule, so add ask rules for whatever you want to approve yourself. A task is a branch and a worktree of a project's repo, which Usher makes in `<repo>_worktrees/` beside the main checkout, with a session of its own. "New task" beside any instruction box starts one. Each session's `claude` runs in a small relay process, so sessions keep running while the hub restarts.

**Cards.** When a session ends its turn it raises a reply card with its message. When it asks to use a tool its rules don't cover, it raises a permission card: allow once, allow always, or deny. A turn that ends while background agents it started are still at work raises no card until they finish; the overview shows what the agent said meanwhile.

**The card page** (`/`) shows one card at a time. Above the card are the turns that led to it: your message, the agent's text, and one line per tool call, each with its output. Beside it, a column shows the project files the reply links to (Markdown rendered with its images, other text as it is, images, and sounds such as WAV with a player) and a Changes tab: the branch's commits since `main`, the files changed, and each file's diff, committed or not. From that tab you can merge the branch into the one it came from and push that, or open a pull request with a drafted description (with `gh`). You can reply (paste screenshots into the box), skip, set the card aside for 5 minutes, an hour or a day, or close it. Every card links to the session's full transcript, and "old cards" lists each card you have dealt with. "take over in Ghostty" opens the session in a terminal, and the card shows the `claude --resume` command for any other terminal.

![A card from a task, with the conversation above it and the branch's changes beside it](docs/card.png)

*A card: the task's reply, the tool calls that led to it, and its diff beside it. The tabs above the diff hold the sound and the notes the reply links to.*

**The order** is computed by code, never chosen by a model. Cards from the project in focus come first. The rest go by the project's weight, and among equal weights the card that has waited longest goes first. A skipped card goes to the back, and a card set aside with "not now" leaves the queue until its time comes. "stay here" on a card puts its project in focus (a repo covers its tasks): its cards come first, and other projects' cards show once each while it works.

**The overview** (`/overview`) has one row per project or task: its title, its state (waiting, asks permission, working, idle, error) and for how long, what you said last and what the agent said back. Rows can be grouped by need, repo or weight, and sorted by need, start, last activity or weight. ⋯ opens a row's recent history, weight, links and instruction box; grouped by weight, a row can be dragged to another weight. A short model call titles each piece of work from the messages you send.

**The usher agent** is the chat on the overview, also reachable from a box in the card page's bar. It sees every row and card, and reads cards and transcripts when you ask it to judge something. Ask it to "brief me", "stay on todo-app until 3", "set the cache card aside for an hour" or "start a task in blog to add an RSS feed": it sets weights, the focus and "not now" itself, and starts the tasks you ask for. What it only suggests (a task you did not ask for, a message to a session, finishing a task) comes as editable text with a button, and nothing reaches a session until you click. It never answers cards.

**Merge and close.** Send a task "merge and close", as a reply to its card or from its row, and its session merges the branch into the main branch, after bringing it up to date and running the project's checks. Usher then checks that the merge landed before it removes the task's session, worktree and branch. If anything fails, the task stays. "finish" on a task's row removes a task whose work is already merged.

**Keys.** ⌘↩ sends a reply or an instruction. On a card, ⌘→ skips it and ⌘⌫ closes it, unless the reply box has something in it. ⌘↑ goes to the overview from any other page (Ctrl+↑ off a Mac).

## Getting started

### Requirements

- macOS. It is the only platform Usher has been used on. "take over in Ghostty" needs [Ghostty](https://ghostty.org); elsewhere, copy the command the card shows.
- Python 3.12 or later, and [uv](https://docs.astral.sh/uv/).
- git.
- Claude Code, signed in with a Claude plan or an API key. The Agent SDK brings its own `claude` and uses your Claude Code sign-in; the `claude` on your PATH is needed only to take a session over in a terminal. With a plan, every session draws on the same usage limits as your interactive use, so start with two or three projects.
- Optional: [`gh`](https://cli.github.com), signed in, for pull requests from the Changes tab; `git gui` for its button on a card.

### Install

```sh
git clone https://github.com/cwag-gh/usher.git
cd usher
uv sync
```

### Add your projects

Copy `usher.example.toml` to `usher.toml` (git ignores it) and add a `[[project]]` table for each repo:

```toml
[[project]]
name = "todo-app"            # letters, digits, '-' and '_'
path = "~/dev/todo-app"      # the repo's root
weight = 2                   # starting weight; change it on the overview afterwards
# model = "claude-opus-5-5"  # the default
```

The database, `usher.db`, goes beside `usher.toml` unless `db` says otherwise, and `usher_model` sets the usher agent's model. Tasks need no entry: Usher makes their worktrees itself. To add a project later, add its table and restart the hub.

### Run it

From a plain terminal, not from inside a Claude Code session:

```sh
uv run usher
```

It prints its addresses: the card page at http://127.0.0.1:8765/ and the overview at http://127.0.0.1:8765/overview. Options: `--config PATH`, `--port N` and `--verbose`.

On the overview, open a project's ⋯, type an instruction, and press Send to give it to the project's own session, or "New task" to start it in a worktree of its own. Answer cards at `/`.

Ctrl-C stops the hub. Sessions keep running in their relays, and the next start takes each one up where it is. A relay with no hub for a day ends its session; `pkill -f usher.relay` ends them all. Relays, titles and the usher agent's own files are kept under `~/.cache/usher/`.

## Working on Usher

- `scripts/check.sh` runs the formatter, linter, strict type-check and tests, with no model calls. `uv run pytest -m live` runs the one test that uses a real session.
- To use Usher while you change it, start the hub with `scripts/start-hub.sh` from the main checkout. It runs the hub from a worktree of its own, `<main checkout>-run`, at `master`'s latest commit, with the main checkout's `usher.toml` and database, so a merge into `master` changes nothing the running hub reads. To take a merge up, stop the hub and run the script again.
- `PLAN.md` is the original plan, `BACKLOG.md` the list of what to build next, and `docs/sdk-notes.md` records how the Agent SDK behaves in practice.

### Screenshots

The screenshots come from `scripts/demo.py`. It builds made-up repos, transcripts, cards and a chat in a scratch folder (`/tmp/usher-demo`), serves them with a stand-in agent that calls no model, and captures the overview and a card with headless Chrome. `uv run python scripts/demo.py` writes `docs/overview.png` and `docs/card.png` again; with `--serve`, it keeps the demo hub running so you can click around.
