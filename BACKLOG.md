# Backlog

The working list of what to build next. Claude keeps this file; the user sets the order.

- **Sources.** Each entry cites where it came from: a line in `NOTES.md`, quoted with its date, or one of the plan's first-guess ideas (P1 to P13 below, first listed in `PLAN.md`). `NOTES.md` is the user's log and is never edited; its notes are filed here instead.
- **Order.** "Up next" is in order, and its first entry is what to build next. Claude proposes where a new entry goes; the user decides.
- **Done.** The commit that finishes an entry also moves it to Done.

Filed from `NOTES.md` through 2026-12-01, the note ending "or a list of images".

## Up next

### 1. Several worktrees of one repo

- **From:** NOTES 2026-12-01: "We're going to need a better summary title on the overview (probably longer and more descriptive)", because work will be "multiple instances (worktrees) of the same repo". The user put it next on 2026-12-01.
- **Today:** a project is one folder in `usher.toml`, with one session. Work in another worktree is invisible to Usher: webapp's agent worked in `webapp_worktrees/login-fixes` from the main checkout's session, so its diff never showed it. Usher's own session is already a worktree (`usher-dev`), set up by hand.
- **Proposed shape:** `usher.toml` lists repos. A task is a session in a worktree of a repo, with a title. From the overview, "new task" on a repo asks for a title and a first instruction, then creates a branch and a worktree from the repo's main branch and starts the session there. A row shows the task's title, with its repo and branch. When the branch is merged, "finish" removes the worktree; it refuses while anything is uncommitted. An existing worktree can be added as a task.
- **Questions for the user:**
  1. Should Usher create the worktrees, or should you create them and tell Usher?
  2. Who writes the title: you, when you start the task, or the agent, from the first instruction?
  3. Where do worktrees go? `<repo>_worktrees/<name>` beside the repo is webapp's pattern.
  4. On the overview, should a repo's tasks be grouped together, or should every task be a row of its own?
- **Size:** large. Changes what a project is in the database, the overview and the config.

### 2. The diff in the column beside the card

- **From:** The user, 2026-12-01: "have the git diff view as another artifact view on the side. But we'll need some way of having a list of files changed, then the actual per file changes. Not sure if that means 3 columns, or if there is a clever way of organizing things."
- **Proposed shape:** the card's "git diff" link opens a "Changes" tab in the column. At the tab's top, pinned while you scroll, a list of changed files (path, lines added and removed), and below it each file's diff, folded. A click on a file in the list opens its diff and scrolls to it. That's one column, not three, so the card keeps its width. A third column for the file list could come later for wide screens if one column feels cramped.
- **Size:** medium. It needs entry 1's worktrees to show the right branch.

## Needs a decision

Not ordered yet. Each needs a choice from the user before it can be built.

- **All cards at one level on the overview.** NOTES 2026-12-01: "why does it list the number of cards in each repo? I want all cards to sit at the same level, independent of repo". A flat list of waiting cards would replace the per-project "N cards" link added in `bb7cd6d`. Replace it, or keep both?
- **Not now.** NOTES 2026-12-01: "some way of saying "can't do this now / don't want to do this now" ... brought back up every once in a while ... Or, is that what the "Skip" button does?" Skip already sends a card behind every card not skipped, so it comes back only when everything ahead of it is answered, and new cards keep going ahead of it. A timed return ("in two hours") would be a new queue rule. When should a card come back?
- **Suggest a reply.** NOTES 2026-12-01: "We should pre-populate the reply ... or have some way of "accepting" the default response". The agent would have to propose the reply. Close to P3.
- **More in the column beside the card.** The column now shows the text and Markdown files a reply links to (Done). Still open, from two notes: NOTES 2026-12-01, Usher as "a jumping off point to do a thorough review" with "list of links on the other" side (Finder, a terminal, the git GUI, the diff); and "a document, or a list of things, or a list of images". Images, links to open things on the Mac, and a way to comment on part of a file rather than in the reply box. Which first? The Ghostty take-over link (Done) is the first jumping-off link; P6 is a diff view to comment on.
- **Gentler switching between cards.** NOTES 2026-12-01: "switching between cards is still somewhat of a shock", with a helper agent presenting cards, staying "on one card / project for a little while, as opposed to quickly doom-cycling open cards", and maybe "a color theme" for each card. The colour per project is Done. Still open: the helper (P1), and staying on one project for a while (a cost for switching project is part of P4).

## Ideas from the plan

The plan's thirteen first-guess ideas, in its order of value for effort. None is designed in detail, on purpose.

| # | Idea | Shape in one line | Build it when |
| --- | --- | --- | --- |
| P1 | Helper chat | An Opus session with three hub tools: read state, set a weight, send an instruction. "What's going on?" returns the overview with a short summary | You want to talk instead of click. This is the other half of the original idea |
| P2 | Phone access | The same pages on the Tailscale address with a token, plus a phone layout | You want to answer cards away from the desk |
| P3 | Typed questions | An `ask_human` tool with options, a recommendation, estimated minutes and a blocking flag | Reply cards take too much reading |
| P4 | Better ranking | Score = weight × urgency × age ÷ estimated minutes, with a cost for switching project | The simple order shows you the wrong card. Needs P3 |
| P5 | Time budgets | Minutes per project per day, "I have 20 minutes", priorities that expire nightly | You start planning your day from the overview |
| P6 | Rendered diff cards | Approve, comment or reject on a proper diff view | Plain `git diff` text is not enough |
| P7 | Push | A phone notification for blocking cards only | Cards wait too long unseen. Needs P2 |
| P8 | Activity strip | A 24-hour bar per project, coloured by state | You want to see where you are the bottleneck |
| P9 | Windows node | The same package dials out to the hub, runs GPU jobs, streams logs and raises a card on finish or failure | An agent needs the GPUs |
| P10 | Fable consult | One bounded call when a worker fails twice, on a big decision, or on request, with a daily cap | Opus gets stuck |
| P11 | Auto-answers | The helper answers listed categories per project, with a log | The same trivial questions keep reaching you. Needs P1 and P3 |
| P12 | Modes | Delegate, collaborate and tutor; tutor cards appear only in learning blocks | You add a project whose goal is your understanding |
| P13 | Drawing card, Emacs client | A shared canvas card; a thin client on the same API | Later |

## Done

- **A colour per project.** NOTES 2026-12-01: "maybe each card needs a color theme, to help me understand where we are with things"; the user chose it on 2026-12-01. Each project has a hue, in `usher.toml` order from eight well-separated ones (red is left out; it means an error). The card and its file column have a bar in it, the project's name is in it on the card, the overview and the transcript, diff and file pages, an overview row has a stripe of it, and the rule beside the agent's text above the card is a tint of it.
- **Claude Code's own system prompt for Usher sessions.** Found 2026-12-01: with `system_prompt` unset, the SDK passed `--system-prompt ""`, so sessions never had the prompt Claude Code uses in a terminal (docs/sdk-notes.md, Step 2 note 5). The user chose it on 2026-12-01. Every session now gets the `claude_code` preset, with a short section appended (`USHER_PROMPT` in `agent.py`) that tells each project's agent what raises a card, that subagents still running hold it back but a background shell does not, to link a project file to show it beside the card, and to ask questions in its reply.
- **Files beside the card.** NOTES 2026-12-01: "a way of viewing simple artifacts for review at the same time as the chat, like the web interface of claude. So, on the right side, it can show me a document"; the user, 2026-12-01: "Let's start with a simple text/markdown view". A project file the reply links to, such as `[the backlog](BACKLOG.md)`, shows in a column to the right of the card: Markdown rendered, other text as it is, with a tab for each file. A click on the link in the reply shows it there, and each file opens on a page of its own too. Links leaving the project are ignored. An agent shows a file by linking it, so even a card raised before this change gets its column; every session is told so in the prompt Usher appends to Claude Code's.
- **A review pass over the whole project.** The user, 2026-12-01: "conduct a review pass on the whole project for bugs, performance, simplicity and UI clarity and consistency. Implement all fixes." Two reviewers, one for the code and one for the pages, plus screenshots of every page. The fixes are in `e24381f` (the pages) and `9545976` (the code). Left as they were:
  - Two hub sessions on one id would need the CLI to die within the ~30 ms a send spends checking the transcript.
  - A project whose `path` changes in `usher.toml` keeps its old session id.
  - `/overview` renders its rows twice to version them; it takes about a millisecond.
- **No card while background agents still work; the overview says where it is.** The user, 2026-12-01, replying to a card: "you shouldn't return me to an active card until you're actually done with all tasks (or need a decision from me)", and "a quick summary of where we are in the overview". A turn that ends while subagents the session started are still running raises no card: its text shows on the overview as "Agent said: …" and the project stays "working". The card comes when a turn ends with none running. A turn that ends while only a background shell runs still raises a card, since a shell such as a dev server may never end (docs/sdk-notes.md, Step 2 note 3).
- **A subagent's report no longer looks like a take-over.** Not from NOTES: on 2026-12-01 a reply to a card made the hub think the session had been continued in a terminal, and its reconnect killed two running reviewers and the preview hub. Take-overs are now told by the transcript's `entrypoint` (Step 2 note 2).
- **Overview rows: one header line and a linked name.** NOTES 2026-12-01: "we have two "units" of header rows, when I think we can put all of that information into a single header row", and "shouldn't the title _be_ the transcript link? I mean, that's the card, right?" Name, state, card count and activity share one line, with the weight and the transcript and diff links at its end; "You said" is under it. The name opens the conversation: the project's card when one is waiting, otherwise its transcript. The card count is plain text again, since the name now links to the card.
- **Take over in Ghostty with one click.** NOTES 2026-12-01: "can we make that an active link? I prefer to use Ghostty as my terminal." The card's footer has a "take over in Ghostty" link: a new Ghostty window opens in the project, running `claude --resume <id>` in your login shell, and stays open on a shell when claude exits. The command is still there to copy.
- **The diff page shows the session's work.** NOTES 2026-12-01: "The "git diff" link doesnt seem to do much right now". It showed only uncommitted changes, and agents commit. On a side branch it now lists the commits since the repo's main branch (`origin/HEAD`, else `main` or `master`) and shows one coloured diff since then, committed or not; on the main branch it compares with the upstream. Untracked files are listed. Work done in another worktree still won't show; see "Several worktrees of one repo".
- **The card shows its turn.** NOTES 2026-12-01: "To properly reply to a card, much of the time I need to understand the transcript and how we got here." The user chose this shape on 2026-12-01. The last three turns sit above the card, with a link to any earlier ones in the transcript: your messages, the agent's text and one line per tool call. The card opens scrolled to its top, with a one-line "You:" reminder of what you asked, and the cursor in the reply box.
- **One line per tool call in the transcript.** NOTES 2026-12-01: "when running lots of tool calls, and they are collapsed, the view conveys no information but takes up a lot of vertical space". Each call is one line naming the command, file or pattern, with its input and result folded under it; a failed call's name is red. The transcript is read off the event loop.
- **The hub prints its address at startup.** NOTES 2026-12-01: "Starting the hub printed no URL". `5a1c465`.
- **Use the screen better.** NOTES 2026-12-01: "We need to do a better job using all of the screen area". Smaller text, less whitespace on the overview and card pages, and a wider card. `d5d5e5f`.
- **One screenshot no longer ends a session.** Not from NOTES: on 2026-12-01 Usher's own session crashed when a tool result held a large image. The SDK's message limit is now 64 MB. `4fca352`.
- **The overview's card count links to that project's card.** Not from NOTES: on 2026-12-01 the user could not get back to the usher card, which was queued behind others. `bb7cd6d`.
