# Tools for running several coding agents, December 2026

Checked on 2026-12-29. The usher agent gathered the first findings that day from summaries of web pages; the ones a design rests on were then read again at their source, and corrected below. "Not verified" means only a summary said so. Usher's own numbers come from its database, read the same day.

## In short

1. **The tools are converging on one shape**: an inbox of sessions sorted by who needs you, a worktree each, a diff to review. Usher has that shape too.
2. **They help you notice a waiting agent sooner. In the pages read, none holds other projects back for a set time and hands them over as a batch.** The nearest are mutes and quiet hours. The search was not exhaustive.
3. **Usher's own focus does not protect focus either.** It reorders the queue, and most cards are now opened from the overview, which it leaves alone.
4. **Worth taking**: comments on diff lines, a diff of the last turn, and answering from the list. Usher's gap in coordination is smaller than "agents that talk to each other": its tasks do not know they touch the same files.

## What the others do

| Tool | What it is | Worth knowing |
| --- | --- | --- |
| [T3 Code](https://github.com/pingdotgg/t3code) | MIT. Desktop, web and phone clients of one server; Claude Code, Codex, OpenCode and others. v0.1.18, 26 December | The strongest at review; see below |
| [Claude Code agent view](https://code.claude.com/docs/en/agent-view.md) | Built into the CLI; research preview | Ready for review and Needs input sit above Working and Completed. Space opens a peek panel with the question, and a reply goes from there; a permission dialog still needs the session opened. A pull request that needs review or fails its checks moves its session to Ready for review |
| [VS Code 1.150](https://code.visualstudio.com/updates/v1_150) | Agents window, 9 December | Inbox grouped by what needs you. In preview: priorities you write in `~/.copilot/inbox.md`, and a model that flags finished sessions whose last message needs an answer. Sessions over several repos and handoff to web or mobile are experimental |
| [Herdr](https://github.com/ogulcancelik/herdr) | Apache 2.0. Terminal multiplexer in Rust | The strongest at coordination; see below. Its terminals outlive the client, but not a restart of its server |
| [cmux](https://cmux.com/docs/notifications.md) | Mac terminal | Desktop alerts stay quiet while you look at that workspace. The ring on a waiting pane is in the [nightly docs](https://cmux.com/docs/nightly/next/notifications.md), not the stable ones; so are quiet hours (not verified) |
| [Conductor](https://siliconangle.com/2026/11/04/meta-acquires-ai-coding-startup-conductor-whose-app-runs-several-coding-agents-at-once/) | Mac app, bought by Meta, 4 November | Closing in stages: no new sign-ups; local apps work until early 2027. [Omniscio's list](https://omniscio.com/compare/ai-coding-agent-managers) quotes Conductor saying on 13 November that it "is not shutting down", so the reports conflict |
| [attention-manager](https://github.com/IschanLois/attention-manager) | Tiny (0 stars) | Ranks by the risk of what an agent is about to do: keyword rules set the floor, and a small local model may raise a verdict, never lower it |
| [Heard](https://heard.dev/guides/manage-multiple-coding-agents) | Speaks agents' updates aloud | Skips routine steps; can be muted |

Omniscio's list of 15 tools is a vendor's, with its own product in it. It has no column for focus or for review.

**T3 Code, on review.** [Select lines in a diff or file](https://github.com/pingdotgg/t3code/blob/main/docs/user/diffs.md) to leave a comment; the comments collect in the message box and go to the agent in one message. [A turn's diff](https://github.com/pingdotgg/t3code/blob/main/docs/user/source-control.md) shows only that turn's edits; others show uncommitted work, single commits and the whole branch. Hidden git checkpoints also [rewind the conversation and files](https://flaviocopes.com/t3-code.md). A watched pull request is checked every 2 minutes and wakes the agent on a failed check, a comment or a conflict (the first findings called this "PR Watch"; the docs say watch or babysit). [Snooze](https://github.com/pingdotgg/t3code/blob/main/docs/user/thread-sidebar.md) ends early on an approval, question, error or new message. A message sent mid-turn either queues or steers the running turn. The approval badge was not verified.

**Herdr, on coordination.** Agents drive it by [commands](https://herdr.dev/tui/docs/agent-automation/): `herdr agent start reviewer`, `herdr agent prompt reviewer "…" --wait`, `herdr agent wait reviewer --until blocked`. [Blocked and done](https://herdr.dev/docs/agents) roll up from pane to tab to workspace, and done stays until you have looked.

## Evidence on attention

- **[A shadowing study of 11 developers](https://arxiv.org/html/2610.33588)** (October 2026; sessions of about 90 minutes). Conversation history made it easier to get back into one task; running several made attention harder: "in the back of my mind, I'm like, oh, did that review process finish". The "delegators" averaged 11.7 tasks and 79.7 switches per session, but they are three people, and any brief look counts as a switch. It did not measure waiting, or what people did while they waited. It suggests showing evidence for checking work, and progress, blocks and dependencies across sessions; that section was read partly in summary.
- **[Batched phone notifications](https://scholars.duke.edu/publication/1402953)** (field experiment, n = 237, 2019; abstract only). People who got them in three batches a day felt more attentive and less stressed. People who got none were more anxious. The abstract contradicts itself on productivity. The lesson taken: hold things until a known time, rather than silence them.
- **Not found**: any study of whether filling an agent wait with work on the same project beats switching or resting. The focus plan is a bet on that, not a finding.

## Speed

Speed may be part of the answer, as the user suspects: if replies come fast enough, there is no wait to fill.

- Claude's voice mode ran only on Haiku, "which we chose for speed"; it now offers Opus and Sonnet too, in ["the fastest version"](https://claude.com/resources/articles/think-through-hard-problems-in-voice-mode) of the model chosen.
- [Fast mode](https://code.claude.com/docs/en/fast-mode) is up to 2.5x faster with the same quality, but not generally available on Opus 5.6, which Usher's sessions use: Claude Code falls back to 5.5 where it can. On a plan it bills to usage credits only.
- [Effort](https://code.claude.com/docs/en/model-config) is the lever at hand. The documented default for Opus 5.5 and later is `medium` (read in summary); the user's Claude Code settings say `xhigh`, which Usher's sessions inherit. Changing it mid-conversation can miss the prompt cache, which makes the next reply slower and dearer.

## Usher as it is

Its use from 15 to 29 December: 99 cards, all of them replies, with no permission questions; median wait 23 minutes. (The usher agent, a little earlier the same day, counted 98 and 22.)

**What it does well**

- Sessions outlive a restart or update of the hub; Herdr's do not.
- A card has what a decision needs beside it: files, images, sounds, the diff.
- Queued messages, likely replies as keys, permission rules per repo, idle compaction, and "merge and close" with the merge checked.
- An order you can predict, computed by code. VS Code and attention-manager put a model in that place.
- It changes itself from the inside, and records enough of its use to judge a feature by.

**Where it is weak**

- **Focus.** Unused in these two weeks, though not "never": it was set twice before, both times by telling the usher agent that a project was the day's work, with no end. It then ran for 1.4 and 5.3 days, while 62% and 25% of the cards dealt with were other projects'. Skip went from 147 uses in the first eight days to none since 8 December.
- **The queue is mostly bypassed.** Since 15 December, with two or more cards open, the one dealt with was the queue's first about a quarter of the time (25 of 101; weights partly reconstructed). Cards are picked from the overview.
- **Code review.** The diff is text to read. You cannot comment on a line, only describe the place in the reply box. There is no line number, no view of what the last turn changed, and no mark for what you have read. A notebook shows as raw JSON.
- **Coordination.** Up to 10 tasks of one repo have been open at once, and Usher says nothing when two change the same file. The warning is written into instructions by hand: that another task is at work on the README, say, so leave it alone. Nor can a task wait for another to merge.
- **Interface.** The overview is where cards are picked, but it clips a card to one line and cannot answer it. A session's page has no box to write in while it works. The bar and a card's footer have collected links one at a time.

## What to take

| Take | From | Where it goes |
| --- | --- | --- |
| Comments on diff lines, sent as one message | T3 Code | Backlog, with P6 |
| The diff of the last turn | T3 Code | Backlog |
| Read and answer in the list | Agent view | Backlog |
| Known overlaps and dependencies between tasks | The study | Backlog |
| Hold until a set time, then a batch | The notification experiment | [FOCUS-PLAN.md](../../FOCUS-PLAN.md) |

**Not now.** Agents that prompt each other: `PLAN.md`'s rule 2 says no model passes work between sessions, and nothing in use has called for it. A model that ranks or flags cards: the order is meant to be predictable, and sessions already mark their own questions with likely replies. Rewinding files: Stop and git cover it so far. Watching pull requests, sessions over several repos, a phone client (P2): no sign of need in these two weeks.
