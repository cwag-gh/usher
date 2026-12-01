# Backlog

The working list of what to build next. Claude keeps this file; the user sets the order.

- **Sources.** Each entry cites where it came from: a line in `NOTES.md`, quoted with its date, or one of the plan's first-guess ideas (P1 to P13 below, first listed in `PLAN.md`). `NOTES.md` is the user's log and is never edited; its notes are filed here instead.
- **Order.** "Up next" is in order, and its first entry is what to build next. Claude proposes where a new entry goes; the user decides.
- **Done.** The commit that finishes an entry also moves it to Done.

Filed from `NOTES.md` through 2026-12-01, the note ending "or a list of images".

## Up next

### 1. One line per tool call in the transcript

- **From:** NOTES 2026-12-01: "when running lots of tool calls, and they are collapsed, the view conveys no information but takes up a lot of vertical space".
- **Why:** each call shows as two collapsed lines, "Bash" and "result". The note says card view, but the card shows only the agent's final message, so this is the transcript page.
- **Shape:** one line per call saying what it did, such as `Bash · git status --short` or `Read · src/usher/web.py`, with the result folded in under it.
- **Size:** small. Entry 2 reuses these lines.

### 2. The card shows its turn

- **From:** NOTES 2026-12-01: "The distinction between Cards and Transcript is a little confusing. To properly reply to a card, much of the time I need to understand the transcript and how we got here."
- **Decided:** 2026-12-01, the user chose this shape over a link or "a summary of interactions in a separate column".
- **Shape:** the card shows the whole turn that raised it: your message, one line per tool call as in entry 1, then the reply. Earlier turns are a scroll up away, and the full transcript stays linked.
- **Size:** medium. Needs entry 1.

### 3. The diff page shows the session's work

- **From:** NOTES 2026-12-01: "The "git diff" link doesnt seem to do much right now".
- **Why:** the page runs `git status --short` and `git diff HEAD` in the project folder, so it shows only uncommitted changes. Agents commit their work, so after a commit the page is nearly empty.
- **Shape:** the branch's commits since it left the repo's main branch (`origin/HEAD`, else `main` or `master`), their combined diff, then anything uncommitted.
- **Size:** small. Work done in another worktree still won't show; see "Several worktrees of one repo".

### 4. Take over in Ghostty with one click

- **From:** NOTES 2026-12-01: "can we make that an active link? I prefer to use Ghostty as my terminal."
- **Shape:** a button on the card that opens Ghostty in the project folder, running `claude --resume <id>`. The first of the jumping-off links below.
- **Size:** small.

### 5. Overview rows: one header line and a linked name

- **From:** NOTES 2026-12-01: "we have two "units" of header rows, when I think we can put all of that information into a single header row", and "shouldn't the title _be_ the transcript link? I mean, that's the card, right?"
- **Shape:** name, state, activity, weight and links on one line, with the name as a link.
- **Question:** should the name open the transcript or the project's card? Once the card shows its turn (entry 2), the card seems the better target.
- **Size:** small.

## Needs a decision

Not ordered yet. Each needs a choice from the user before it can be built.

- **All cards at one level on the overview.** NOTES 2026-12-01: "why does it list the number of cards in each repo? I want all cards to sit at the same level, independent of repo". A flat list of waiting cards would replace the per-project "N cards" link added in `bb7cd6d`. Replace it, or keep both?
- **Several worktrees of one repo.** NOTES 2026-12-01: "We're going to need a better summary title on the overview (probably longer and more descriptive)", because work will be "multiple instances (worktrees) of the same repo". A project is one folder in `usher.toml` today, so this changes what a project is. It also explains why webapp's work in `webapp_worktrees/login-fixes` never shows in its diff.
- **Not now.** NOTES 2026-12-01: "some way of saying "can't do this now / don't want to do this now" ... brought back up every once in a while ... Or, is that what the "Skip" button does?" Skip already sends a card behind every card not skipped, so it comes back only when everything ahead of it is answered, and new cards keep going ahead of it. A timed return ("in two hours") would be a new queue rule. When should a card come back?
- **Suggest a reply.** NOTES 2026-12-01: "We should pre-populate the reply ... or have some way of "accepting" the default response". The agent would have to propose the reply. Close to P3.
- **A second column on the card page.** Two notes ask for one. NOTES 2026-12-01: Usher as "a jumping off point to do a thorough review", with "the chat on one side, and list of links on the other": Finder, a terminal, the git GUI and the diff. And: "a way of viewing simple artifacts for review at the same time as the chat, like the web interface of claude. So, on the right side, it can show me a document, or a list of things, or a list of images." What goes in the column, and how does an agent choose the artifacts to show: files it changed in the turn, files its reply names, or a tool it calls? Up next 4 is the first link; P6 is the diff view.
- **Gentler switching between cards.** NOTES 2026-12-01: "switching between cards is still somewhat of a shock", with a helper agent presenting cards, staying "on one card / project for a little while, as opposed to quickly doom-cycling open cards", and maybe "a color theme" for each card. The helper is P1 and a cost for switching project is part of P4. A colour per project is small and could come first.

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

- **The hub prints its address at startup.** NOTES 2026-12-01: "Starting the hub printed no URL". `5a1c465`.
- **Use the screen better.** NOTES 2026-12-01: "We need to do a better job using all of the screen area". Smaller text, less whitespace on the overview and card pages, and a wider card. `d5d5e5f`.
- **One screenshot no longer ends a session.** Not from NOTES: on 2026-12-01 Usher's own session crashed when a tool result held a large image. The SDK's message limit is now 64 MB. `4fca352`.
- **The overview's card count links to that project's card.** Not from NOTES: on 2026-12-01 the user could not get back to the usher card, which was queued behind others. `bb7cd6d`.
