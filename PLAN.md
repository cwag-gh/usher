# Usher: attention coordinator build plan

Dec 1, 2026

## Goal

Build the smallest Usher that can run real work, use it for about a week, and decide from use whether the one-card-at-a-time idea deserves more. Everything past that is a backlog, steered from inside Usher.

Usher is a single-user coordinator for parallel agent sessions. It shows you the one item that needs your attention, and an overview of everything running when you ask.

v0 has to answer two questions:

1. Is answering one card at a time better for you than switching between terminal tabs?
2. Can Usher host its own development, so the next features are built through it?

### How to run this plan in Claude Code

1. Export this doc as Markdown and save it as `PLAN.md` in an empty git repo.
2. Start a session there with: *"Read PLAN.md. Do Step 0 only. Stop and report against its checks."*
3. Do Step 1 in a second session. From Step 2 on, the work happens inside Usher.
4. Build only what the v0 spec lists. The backlog is not a to-do list for the build.

## v0 at a glance

One process on the Mac hosts an agent session per project and serves two pages. There is no helper model, no phone and no second machine in v0.

&#91;embedded content: v0 architecture · browser, hub, sessions\]

| In v0 | Left for the backlog |
| --- | --- |
| One Python process on the Mac | Phone access and push |
| One agent session per project | The Windows node and GPU jobs |
| A card when a session finishes a turn or needs a permission | Typed questions with options and time estimates |
| A queue ordered by project weight, then waiting time | The scoring formula, budgets and time boxes |
| A focus page and an overview page | The helper agent, summaries and Fable |
| One weight per project as the only priority control | Auto-answers, modes and tutor blocks |

## v0 spec

This section is everything Step 1 builds. If something is not here, it is not in v0.

### Stack

- Python 3.12+ with `uv`; `ruff`, `pyright` in strict mode and `pytest`.
- FastAPI and Jinja templates, with htmx loaded from a script tag. Pages poll every 2 seconds. No JavaScript build.
- The Claude Agent SDK (`ClaudeSDKClient`) for sessions.
- SQLite through the standard library. No ORM.
- One `usher.toml`: for each project a name, a path, a model and a starting weight.

Python rather than your guidance's Go default, because the Agent SDK is offered for Python and TypeScript.

### Sessions

- One session per project, started the first time you send that project an instruction, with the project directory as its working directory.
- It loads the project's own `CLAUDE.md`, hooks, skills and permission rules, as Claude Code would there.
- The hub stores each session's SDK id. After a restart it resumes the session by id when the next message is sent.
- The model is set per project and defaults to Opus (`claude-opus-5-5`).

### Cards

Two kinds only.

| Kind | Created when | Shows | Actions |
| --- | --- | --- | --- |
| `reply` | A session finishes its turn | The agent's final message, rendered from Markdown | Reply, skip, close |
| `permission` | A tool call is not covered by the project's rules | The exact command or edit | Allow once, always allow, deny |

Every card also carries three links: the full transcript, a plain `git diff` of the project, and the command to take the session over in a terminal.

### Queue

The next card comes from the highest-weight project; ties go to the card that has waited longest. Skipping a card sends it to the back. That is the whole rule in v0, written as one pure function.

### Pages

- **`/` (focus):** the next card and nothing else. When the queue is empty it says so and links to the overview.
- **`/overview`:** one line of counts, then one row per project.

Each overview row shows the state (working, waiting on you, idle, error), your last instruction, the time of last activity and the cards waiting. It has a weight control and a box to send that project an instruction.

The overview is how you see everything at once and say what matters more. The instruction box is also how you start work.

### Data

Three tables:

- `projects`: the config plus weight, session id and state.
- `cards`: project, kind, body, state, answer and timestamps.
- `events`: an append-only log of timestamp, project, type and payload.

### Build environment

- `CLAUDE.md` with the layout, the four commands (format, lint, type-check, test) and two rules: no model calls in the test suite, and never restart the hub from a session.
- A Claude Code hook runs the four commands after each edit.
- The queue and the card lifecycle are pure functions with table-driven tests. One test marked `live` uses a real session and runs only on request.

## Build steps

Three steps. Each ends with its checks passing and a commit.

### Step 0: Spike

About half a day. Throwaway scripts in `spike/`, findings in `docs/sdk-notes.md`. Three assumptions decide whether the spec stands.

- [ ] A session started in a project directory answers a prompt and has loaded that project's `CLAUDE.md`.
- [ ] The session is resumed by id from a new process and remembers the earlier exchange.
- [ ] A permission callback that waits 10 minutes before allowing still completes.
- [ ] Noted, not required: whether `claude --resume <id>` opens the same session in a terminal.

If the third check fails, permission requests are denied at once and the agent asks in its reply instead. The rest of the spec is unchanged.

### Step 1: The loop

Build the v0 spec.

- [ ] Two real projects run at once, and each produces a `reply` card.
- [ ] `/` shows exactly one card; replying continues the right session and then shows the next card.
- [ ] A command outside a project's rules produces a `permission` card; allow and deny both work.
- [ ] After a hub restart no card is lost, and replying to an old card continues its session with context.
- [ ] `/overview` shows the right states and counts; changing a weight reorders the queue.
- [ ] The test suite runs in under 10 seconds with no model call, and `pyright` strict is clean.

### Step 2: Usher builds Usher

1. Add Usher's own repo as a project. Its session works in a separate git worktree on a branch; the running hub stays on the main checkout.
2. You merge and restart the hub by hand. A session that was mid-turn at the restart gets a `reply` card saying it was interrupted.
3. Pick the first backlog item and build it through cards.
4. Keep `NOTES.md`. Each time Usher annoys you or you reach for a terminal, write one line.

- [ ] One backlog item is merged without opening a separate Claude Code session in a terminal.
- [ ] After about a week of use you review `NOTES.md` and decide: continue, change the idea, or stop.

## Backlog

Thirteen ideas in a first-guess order of value for effort. None is designed in detail, on purpose: `NOTES.md` from real use should reorder, reshape or delete them.

| # | Idea | Shape in one line | Build it when |
| --- | --- | --- | --- |
| 1 | Helper chat | An Opus session with three hub tools: read state, set a weight, send an instruction. "What's going on?" returns the overview with a short summary | You want to talk instead of click. This is the other half of the original idea |
| 2 | Phone access | The same pages on the Tailscale address with a token, plus a phone layout | You want to answer cards away from the desk |
| 3 | Typed questions | An `ask_human` tool with options, a recommendation, estimated minutes and a blocking flag | Reply cards take too much reading |
| 4 | Better ranking | Score = weight × urgency × age ÷ estimated minutes, with a cost for switching project | The simple order shows you the wrong card. Needs 3 |
| 5 | Time budgets | Minutes per project per day, "I have 20 minutes", priorities that expire nightly | You start planning your day from the overview |
| 6 | Rendered diff cards | Approve, comment or reject on a proper diff view | Plain `git diff` text is not enough |
| 7 | Push | A phone notification for blocking cards only | Cards wait too long unseen. Needs 2 |
| 8 | Activity strip | A 24-hour bar per project, coloured by state | You want to see where you are the bottleneck |
| 9 | Windows node | The same package dials out to the hub, runs GPU jobs, streams logs and raises a card on finish or failure | An agent needs the GPUs |
| 10 | Fable consult | One bounded call when a worker fails twice, on a big decision, or on request, with a daily cap | Opus gets stuck |
| 11 | Auto-answers | The helper answers listed categories per project, with a log | The same trivial questions keep reaching you. Needs 1 and 3 |
| 12 | Modes | Delegate, collaborate and tutor; tutor cards appear only in learning blocks | You add a project whose goal is your understanding |
| 13 | Drawing card, Emacs client | A shared canvas card; a thin client on the same API | Later |

## Rules to keep as it grows

Four rules that cost nothing in v0 and are expensive to retrofit.

1. **One thing at a time.** The default page is a single card. Lists appear only on the overview.
2. **No model in the middle by default.** v0 has none. A later helper adds a summary or an answer only where you allow it, and never passes work between sessions.
3. **Order and numbers are computed.** A model may describe the queue; it does not set it.
4. **Every summary links to the raw thing.** The transcript and the diff are always one tap away.

## Risks

| Risk | Mitigation |
| --- | --- |
| The page has to replace the terminal for these sessions | Transcript link and take-over command on every card; `NOTES.md` records each time you use them |
| The SDK behaves differently from the spec | Step 0 settles the three assumptions before anything is built |
| With plan sign-in, all sessions draw on the same usage limits as your interactive use | Start with two or three projects; an API key is the alternative |
| Restarting the hub interrupts running turns | Sessions resume by id, and an interrupted turn raises a card |

## Open decisions

None blocks Step 0. Defaults apply unless you change them.

| Decision | Default |
| --- | --- |
| First two projects | Two active repos you already run in Claude Code |
| Sign-in | Your Claude plan |
| Name | Usher |

## Sources

- [DreamCoder](https://www.dreamcoder.ai/), the tiling workspace this is a response to.
- [Use the Claude Agent SDK with your Claude plan](https://support.claude.com/en/articles/15036540), for how plan sign-in is metered.
- [ccm: An Attention Manager for Parallel Claude Code Sessions](https://yohasebe.com/posts/2026-05-04-ccm-attention-manager/), for ranking sessions by state.
- [I Was Drowning in Claude Code Sessions](https://hackernoon.com/i-was-drowning-in-claude-code-sessions-heres-how-i-hacked-my-way-out), for what goes wrong when a lead agent delegates without observability.
- Your Agentic Development Guidance (December 2026), for the build environment and the single-loop rule.
- To read in Step 0, seen only as search excerpts so far: the Agent SDK [Python reference](https://code.claude.com/docs/en/agent-sdk/python) and [hooks](https://code.claude.com/docs/en/agent-sdk/hooks) pages.
