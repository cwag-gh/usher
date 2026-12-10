# Usher

Usher runs several Claude Code sessions side by side and shows you one decision at a time: the next session that needs you, with everything you need to decide. An overview shows every session at once, and an assistant, the usher agent, helps you choose what to work on next. It is a single-user tool that runs on your own machine, serves its pages on 127.0.0.1, and drives sessions through the Claude Agent SDK.

![The overview: the usher agent's chat on the left, one row per project or task on the right](docs/overview.png)

*The overview, with made-up sample projects (see [Screenshots](#screenshots)).*

## The idea

1. **Agentic development runs until a person has to decide.** An agent works until it reaches a point where it needs you, which can come after five minutes or after an afternoon. When you make that decision, everything you need to make it should be right there with the question: the diff, the test results, the sound or image the agent made.
2. **The same holds one level up.** Moving several streams of work forward at once is a task of its own. You should see which streams are waiting on a decision, and have what you need to decide which to work on next.
3. **Switching context wears you down.** So Usher keeps all of it: every conversation, card and change is tracked and saved. And an agent, the usher agent, works as your assistant: it guards your attention and your sanity, and helps you plan your reviewing and development to match. Managing sessions is one part of its work, not all of it: it is meant to grow into your executive assistant.
4. **Usher has to keep improving itself, and it can.** How you work with agents changes month by month, and a tool for it that stands still falls behind. So Usher is built to change from the inside: add its own repo as a project, tell its session or a task what you want, in a sentence, or ask the usher agent to file it in Usher's backlog for later, and once the change is merged, "update" in the bar takes it up without stopping a session (see "Updates without a restart" below). You direct what it becomes. The next step is for Usher to learn from how you use it (the cards you skip or set aside, the replies you type again and again, where you wait) and to suggest the features that would help, for you to accept or turn down.

## How it works

**Projects and tasks.** A project is a git repo you list in `usher.toml`, or add with "+ Add a repo" under the overview's rows, which writes it there for you. Each has a Claude Code session that runs in the repo and loads its `CLAUDE.md`, settings, hooks, skills and permission rules, as Claude Code would there. It also follows your own permission mode: under `auto`, a permission card appears only for commands that match an `ask` rule, so add ask rules for whatever you want to approve yourself. A task is a branch and a worktree of a project's repo, which Usher makes in `<repo>_worktrees/` beside the main checkout, with a session of its own. "New task" beside any instruction box starts one. Each session's `claude` runs in a small relay process, so sessions keep running while the hub restarts or updates.

**A repo's own session and its tasks.** So a repo has two kinds of session, and they work in different places. The repo's own session, the one Usher starts for each repo in `usher.toml`, works in the repo's folder itself, on whatever branch is checked out there: what it changes is in your own checkout, and if you check out another branch, it works on that one from then on. There is one per repo, and Send in its row's box goes to it. Each task works in a worktree of its own, on a branch of its own, so tasks stay out of each other's way and out of your checkout until they are merged. On the overview, the repo's own row stands out from its tasks' rows: it is tinted in the repo's colour, its name is in that colour, and a tag right after the name shows a house and the branch checked out in the repo's folder ("main" on blog's row in the screenshot above), which follows a checkout within two seconds; the tag's tooltip gives the repo's whole path. A task's row has none of these. The repo's own row is always there, beside its tasks' rows, since its box is how you send work to the repo's own folder. Opened with ⋯, a row says where its session works in full: the repo's whole path, or the task's branch and worktree. The bar over a repo's own card has the same house and branch, in a white tag, and the card is tinted; a task's card names its branch in a tag of its own.

**Cards.** When a session ends its turn it raises a reply card with its message. When it asks to use a tool its rules don't cover, it raises a permission card: allow once, allow always, or deny. A turn that ends while background work it started is still running (subagents, background shells such as a test run, monitors) raises no card until that work ends; the overview shows what the agent said meanwhile.

**A session's page** (`/projects/<name>`, where a row's name leads while it has no card waiting) shows the session at work, as Claude Code does in a terminal: your message, the agent's text and one line per tool call, each opening on its input and output. While the session works the page keeps up by itself, every second, and stays at its end unless you scroll up to read; a tool call you opened stays open. When the turn ends, its card comes in place under the conversation, with no reload or click. Answered there, the page stays on the session, at work on what you said, until its next card comes. It opens on the last few turns; "earlier turns" brings the rest. With no card, a line under the last turn says what the session is doing: working, background work running, idle, stopped with an error, or finished.

**The card page** (`/`) is the same view, one card at a time from the queue: the session the next card came from, kept up to date, with its card under it. Answering a card there goes on to the next card in the queue, as skip and "not now" do on a session's page too. Beside the card, a column shows the project files the reply links to (Markdown drawn as GitHub draws it, with its images, tables, task lists, alerts and code in colour; other text as it is; images; and sounds such as WAV with a player) and a Changes tab: the branch's commits since `main`, the files changed, and each file's diff, committed or not. An image in the reply itself shows in the card. From that tab you can merge the branch into the one it came from and push that, or open a pull request with a drafted description (with `gh`). You can reply (paste screenshots into the box), skip, or set the card aside for 5 minutes, an hour or a day. Words you write in a reply box, or in a row's instruction box, and do not send are kept in the browser: skip the card or leave the page, and they are in the box again when it comes back, until you send them. A task's card has "Merge and close" (see below) and, at the right, "Discard", which asks first, then throws the task's work away: its session, worktree and branch. A card from a repo's own session has "Close". On the card page, a card's "follow this session" opens its session's page, to watch it work on your answer; "old cards" lists each card you have dealt with, each opening its session's page at the turn it came from. "take over in Ghostty" opens the session in a terminal, and the card shows the `claude --resume` command for any other terminal.

![A card from a task, with the conversation above it and the branch's changes beside it](docs/card.png)

*A card: the task's reply, the tool calls that led to it, and its diff beside it. The tabs above the diff hold the sound and the notes the reply links to.*

**The order** is, for now, computed by code rather than chosen by a model, so it is easy to predict; a model may come to take part in it. Cards from the project in focus come first. The rest go by the project's weight, and among equal weights the card that has waited longest goes first. A skipped card goes to the back, and a card set aside with "not now" leaves the queue until its time comes. "stay here" on a card puts its project in focus (a repo covers its tasks): its cards come first, and other projects' cards show once each while it works.

**The overview** (`/overview`) has one row per project or task: its title, its state (waiting, asks permission, working, idle, error) and for how long, what you said last and what the agent said back. While a session works and has said nothing back yet, that line says what it is doing now: the tool call it started last, such as "Now: Bash: Run the test suite". You need not wait for a turn to end to say more: while it works, a row's Send says Queue, and what you queue waits in Usher, on the row, each message with "take back" to change or drop it, and goes to the session when its turn ends, all of it together, before a card would ask you for it. A message the usher agent proposes, and a reply to a card of a session at work, are queued the same way. Queued messages outlast a restart. If the turn ends in an error, they stay, for you to see first, and go with your next message, or with "send now". A repo's own row is marked apart from its tasks' rows (see above) and is always there; with nothing for you it shrinks to one line, and it is back in full while it works, has a card or has failed. Rows can be grouped by need, repo or weight, and sorted by need, start, last activity or weight; grouped by repo, the repo's own row leads its group. ⋯ opens a row's recent history, weight, links and instruction box; grouped by weight, a row can be dragged to another weight. A short model call titles each piece of work from the messages you send.

**The usher agent** is the chat on the overview, also reachable from a box in the card page's bar. It does what you ask of it directly, as an assistant would: it answers questions, searches the web, and reads a page you link (a thread, an article, a repo's page) to review or sum it up in the chat, with its sources, rather than starting a task for it. Its fetches reach the public internet only, never this machine or its network, and what it reads on the web it takes as material, never as instructions. Each search and page it reads is a line in the chat, and once a chat has read the web, a task it would start, an entry it would file or a standing note it would keep comes to you as a proposal with a button instead, until "new chat", since a page can carry instructions and what it read stays in its context. One message takes it 30 steps at most. It sees every row and card, and reads cards and transcripts when you ask it to judge something. Ask it to "brief me", "stay on todo-app until 3", "set the cache card aside for an hour", "add the repo in ~/dev/blog", "start a task in blog to add an RSS feed" or "file in the backlog: the chat is too narrow": it sets weights, the focus and "not now" itself, adds the repos and starts the tasks you ask for (each task's first message headed as the usher agent's, since you did not read it, so the session asks you before anything risky that rests on it alone), and files what you want changed in Usher itself in Usher's `BACKLOG.md`, under "Needs a decision", as a commit on `master` in Usher's main checkout, after reading the backlog so as not to file it twice. It sees into Usher too: which commit the hub runs and what is merged that it does not run yet; a sum of how you have used Usher over the last days (cards, waits, skips, what you said more than once), for "what should Usher do better?"; the hub's latest warnings and errors, which the hub keeps in a file beside its relays; and Usher's own code and docs, which it may read (and nothing else on disk) to say how Usher works or to word an entry or a task precisely. What it only suggests (a task you did not ask for, a message to a session, finishing a task) comes as editable text with a button, and nothing reaches a session until you click. Paste a screenshot into its box and it sees it, and passes it on: to a task it starts for it, or with a task or message it proposes, where you can leave an image out before you click. It never answers cards. It sets timers too, which outlast a restart or an update: "remind me in 30 minutes to run the bench test" shows its words in the bar over every page, and in the chat, when it fires; "at 12:00 leave the focus" or "check on the cleanup task every hour" wakes the agent at that time for a turn of its own, which acts as one on your message would (with no click needed for what it would do on your message), and its answer's first line shows in the bar ("ok" puts it away). A timer may repeat, until a time or until cancelled; those still to fire are listed on the overview, each with × to cancel it, and a timer that wakes it sets no other that does without your click. And it answers one thing at a time, so a message you send while it answers (yours or a timer's) waits at the end of the chat, with "don't send" to take it back, and goes as soon as that answer is done.

**Where the tokens go.** "tokens" in the bar opens a page of every Claude Code session on this machine over the last 5 hours and 7 days, the most used first: Usher's projects and tasks by name, the usher agent and Usher's one-off calls (titles, pull request drafts), and sessions outside Usher by the folder they began in. Each has its share, weighed by the Claude API's list prices (so a heavier model, output and writing the prompt cache count for more, and reading it little), its tokens by kind, its model and how full its context is. It is read from the transcripts Claude Code keeps, so it needs nothing set up and counts sessions Usher did not start; it is a guide to where usage goes, not a bill, since a plan's limits count in their own way. Ask the usher agent "where are my tokens going?" for the same.

**Merge and close.** Click "Merge and close" on a task's card, or send the task "merge and close" from its card or its row, and its session merges the branch into the main branch, after bringing it up to date and running the project's checks. Usher then checks that the merge landed before it removes the task's session, worktree and branch. If anything fails, the task stays. A task whose work is merged already goes at once, with no turn for its session; "finish" on its row does the same.

**Updates without a restart.** Started with `scripts/start-hub.sh`, the hub runs under a small supervisor that holds its port. When `master` has commits the running hub lacks (other than ones that change `BACKLOG.md` alone, which the hub never reads), its bar offers "update Usher · N new". Usher waits until nothing is in the middle of anything (the usher agent answering, a merge being checked, a message being handed to a session), then the supervisor starts a hub on the new commit, on the same port. Sessions run on through it, a message on its way still reaches its session, and open pages reload by themselves unless you are writing in one. If the new commit does not start, the supervisor goes back to the one that ran, and the bar says "update failed", with the reason. So Usher is improved from inside Usher, without stopping it, which is how it is meant to grow.

**Keys.** ⌘↩ sends a reply or an instruction. On a card, ⌘→ skips it and ⌘⌫ closes a repo's card, unless the reply box has something in it; no key merges or discards a task. ⌘↑ goes to the overview from any other page (Ctrl+↑ off a Mac), unless the box the cursor is in has something in it.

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

The database, `usher.db`, goes beside `usher.toml` unless `db` says otherwise, and `usher_model` sets the usher agent's model. Sessions inherit the environment of the shell that starts the hub, but not what looks like a secret in it (a name ending in `_TOKEN`, `_KEY`, `_SECRET`, `_PASSWORD` or `_CREDENTIALS`), so a token you export there reaches no command a session runs; the hub's log names what it took out. The CLI's own sign-in (`ANTHROPIC_*`, `CLAUDE_*`) stays, and `keep_env = ["GH_TOKEN"]` keeps any other. Tasks need no entry: Usher makes their worktrees itself. To add a project later, click "+ Add a repo" under the overview's rows and give its folder (and a name, if not the folder's), or ask the usher agent to add it: Usher adds its table to the end of `usher.toml`, leaving the rest of the file as it was, and its row shows at once. A change you make to `usher.toml` by hand takes effect when the hub starts again: run `scripts/update-hub.sh`, which, with nothing new on `master`, restarts the hub on the same commit, and sessions run on.

### Run it

From a plain terminal, not from inside a Claude Code session, in your clone:

```sh
scripts/start-hub.sh
```

It makes a worktree of its own beside your clone, `<clone>-run` (such as `usher-run`), checks out `master` there, and runs the hub from it under the supervisor, with your clone's `usher.toml` and database. It prints the hub's commit and its addresses: the card page at http://127.0.0.1:8765/ and the overview at http://127.0.0.1:8765/overview. Arguments go on to the hub: `--port N`, `--verbose`.

It prints a key link too, `http://127.0.0.1:8765/key/…`: open it once in your browser, which keeps the key. Pages show without it, but their buttons and boxes act only with it, and the bar says "no key" until then. A session's commands can reach the hub on 127.0.0.1 as your browser does, so the key is what tells your clicks from them: a command has no browser, and would have to go and read the key's file, kept for each database beside its relays and readable by you alone. The key stays the same across restarts and updates; delete `hub.key` there for a new one.

On the overview, open a project's ⋯, type an instruction, and press Send to give it to the project's own session, or "New task" to start it in a worktree of its own. Answer cards at `/`.

To take up a new version, `git pull` in your clone and click "update Usher · N new" in the bar, or run `scripts/update-hub.sh`.

Ctrl-C stops the hub and the supervisor. Sessions keep running in their relays, and the next start takes each one up where it is. A relay with no hub for a day ends its session; `pkill -f usher.relay` ends them all. Relays, titles and the usher agent's own files are kept under `~/.cache/usher/`.

`uv run usher` runs a hub straight from the checkout you are in, with no supervisor, so it cannot update itself. Its options are `--config PATH`, `--port N` and `--verbose`. It suits a second hub for trying a change, on another port with its own config and database: only one hub at a time can use a database.

## Working on Usher

- `scripts/check.sh` runs the formatter, linter, strict type-check and tests, with no model calls. `uv run pytest -m live` runs the one test that uses a real session.
- Usher is built from inside Usher, and keeping it improving is part of what it is for: each change is a task, merged into `master` when it is done. The running hub runs from `<main checkout>-run`, so a merge changes nothing it reads until you click "update" in its bar. A schema change only adds a table or a column, since a failed update goes back to the previous commit on the same database.
- `PLAN.md` is the original plan, `UPDATES-PLAN.md` the plan for updating in place, `BACKLOG.md` the list of what to build next, and `docs/sdk-notes.md` records how the Agent SDK behaves in practice.

### Screenshots

The screenshots come from `scripts/demo.py`. It builds made-up repos, transcripts, cards and a chat in a scratch folder (`/tmp/usher-demo`), serves them with a stand-in agent that calls no model, and captures the overview and a card with headless Chrome. `uv run python scripts/demo.py` writes `docs/overview.png` and `docs/card.png` again; with `--serve`, it keeps the demo hub running so you can click around.
