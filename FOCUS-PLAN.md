# A focus block: one project for a set time

A plan, not built. The user, 2026-12-29: "nothing is helping me yet (including usher!) to focus my attention as opposed to splitting it. There is something unique about agentic work when you want to focus - once you hand something over to the agent, the human ideally has something to do other than just wait for the next agent response (unless its really fast... maybe that's more of the answer)."

The research behind it is in [docs/research/agent-tools-2026-12.md](docs/research/agent-tools-2026-12.md).

## 1. In brief

"underactuated for 90 minutes", said or clicked, starts a block. Until it ends:

- Usher shows only underactuated: its cards, its sessions, its tasks. Everything else is held, on the overview as well as in the queue.
- While its agent works, its page has a box for what comes next and the diff so far.
- At the end, what was held arrives together, on the overview.

The block **replaces** "stay here" and its rule. It does not sit beside it.

## 2. What use says

From Usher's database, 15 to 29 December unless it says otherwise. Usher sees what you send, not what you read, and the numbers are small.

| Seen | So |
| --- | --- |
| With two or more cards open, you dealt with the queue's first about 1 time in 4. You pick from the overview | A block that only changes the queue would do nothing. **It has to cover the overview** |
| In 20 of 30 sampled 90-minute windows, no new card came from another repo; the most was 7 | Holding new arrivals is the smaller half. The larger is what already waits on the overview, and having nothing to do in a wait |
| Of the messages you sent within 30 minutes of the one before, 44% went to another repo (34 of 78) | This is the splitting to reduce |
| Three sittings lasted 45 minutes or more; none stayed on one repo | 90 minutes on one project would be new, not a habit to support |
| A turn's median length runs from under 2 minutes in one repo to over 20 in another | A repo with quick turns is nearly a conversation, where speed matters more than something to do. The others leave real waits |

**Why the focus went unused.** It was set twice, on 4 and 7 December, both times by telling the usher agent a project was the day's work. It had no end, so it ran 1.4 and 5.3 days. Meanwhile 62% and 25% of the cards you dealt with were other projects': the overview still showed them all. While the project worked, Usher offered another project's card, or "Staying on webapp, which is working" and a link to leave. It asked for a decision and gave little back.

**Why this one would be used:**

- It starts where you already are: one click on the overview's row, where you pick work.
- It takes effect at once and visibly: the other rows fold away.
- It gives something back in each wait.
- It ends by itself, so starting one is a small promise.

That is a prediction. Section 7 says how to find out.

## 3. The block

**Starting.** Three ways, all the same block:

- A "focus 90 min" button on each overview row and in the bar over a card, in place of "stay here". One click, no form. It opens the project's card, or its session.
- In words to the usher agent, from the overview or the bar: "underactuated for 90 minutes", "webapp until 3". `set_focus` takes minutes already.
- 90 minutes is the default; the button takes the length you last used.

It covers the repo and all its tasks, also when started from a task. (Today "stay here" on a task covers that task alone.)

**While it runs:**

- The queue, "next card" and its count have only this repo's cards.
- On the overview its rows stay, and the rest fold to one line: "Other projects: held until 15:30 · show". Opening it is allowed, and is counted.
- The bar says "underactuated until 15:30 · +30 min · end". It gives no count of what is held: a number that ticks up is the pull this is meant to remove.
- Other agents work on as usual. Their cards are raised and wait.
- A page you open yourself opens, and answering there does not end the block.

**What breaks through.** Nothing from another project, with one exception: a reminder you set yourself, since you chose its time. In particular:

- *Permission questions* are held too. One stops its agent for up to 90 minutes, but there were none in these two weeks. If that changes, let them through per repo.
- *A session that failed* is held. It waits as safely as a finished one.
- *The usher agent's own timers*, the weekly read included, run on time; their line in the bar waits for the end.

**Ending:**

- At its time, or with "end". Nothing is swapped away under you: the card or page you are on stays, and the bar says "Block over · 3 came in".
- That link opens the overview, unfolded, with a line at the top naming the cards that came during the block, oldest first, each a link. That is the batch. No model sums it up.
- If you are in the middle of something, "+30 min" goes on.
- It does not end early because the project went quiet. The page then says so, and "end" is there.

**The cost.** Another project's finished agent may sit idle up to 90 minutes longer. Cards already wait 23 minutes at the median, and a quarter of them 100 minutes or more.

## 4. Something to do while it works

This goes on the project's own page, under "Working…". It is offered, never opened by itself, so a short turn does not move the page.

| Offer | Where it comes from | In the first version? |
| --- | --- | --- |
| **Another card of this repo** | The queue, from its other tasks. It simply shows as the next card | Yes |
| **What's next**: a box for the next message | You. "Queue" sends it when the turn ends, "New task" starts it now, and unsent words are kept as a draft. All three exist, but only on the overview's rows | Yes |
| **The diff so far** | git, as the Changes tab reads it. Today that column needs a card on screen; here it opens beside the working session, with "reload" rather than moving as you read | Yes |
| **What this turn changed** | A snapshot when each turn starts: the backlog's "What changed since you last answered" | When that is built |
| **An open decision** | The session. Asked, as it is for likely replies, to end a reply with the decisions still open; Usher keeps the list until the next one | Second step |
| **The next spec to write** | The first lines of the repo's plan or backlog, if it has one | Not yet: few of your repos keep one, Usher's aside |

Two limits. In a repo with one session and no tasks, the first offer is always empty. Where the work is in notebooks, the third is poor until they are drawn properly, since the diff shows their raw JSON. In a repo that is both, the box is the real offer for now.

**With nothing worth offering**, the page shows the session at work, the box, and one line: "Nothing else here needs you. Turns here usually take 1 to 6 minutes." The range comes from the project's own recent turns, so you can tell a wait from a break. It never offers another project's work, and never makes something up to fill the time.

## 5. How it fits

| Now | With the block |
| --- | --- |
| "stay here", until left | Gone; the button starts a block |
| Other projects' cards show once each while the project works | Gone. You asked for this on 2026-12-01 ("I think we can show them once"); this plan reverses it |
| Skip during a focus holds the card until it ends | Skip only means "after the others" again |
| "Not now" | Unchanged. Another project's card that comes due during a block waits for its end |
| Weights and the queue's order | Unchanged, within the block and after |
| "leave the focus at 12:00" as a timer | Not needed: every block has an end |
| "webapp is today's focus" | Not a block: hiding everything else all day is too much. The usher agent raises the weight for the day and sets a timer to put it back. It can do both now |

**In the code.** The `focus` setting, `FocusState` and `Hub.set_focus` stay, always with an end, so the version before can still read the database. `ordering.placed` gets simpler: during a block it leaves other projects' cards out, and the "seen once" rule goes. New: the overview's fold, the box and the changes on a working session's page, and a record of the last block for the batch and the counts. No new table, and no model call.

## 6. First version, and after

**First version:** sections 3 and 4's three "yes" rows, with each start, end, extension, look at the held rows and use of an offer logged, and summed in the usher agent's `usage`.

If you want it smaller still, leave out the diff and keep the box.

**Second,** if blocks are used: open decisions as a list, the diff of the turn, and notebooks drawn as cells.

**Later, speed in the project you are in.** In a repo with quick turns this may matter more than anything in section 4.

- Your settings run sessions at `xhigh` effort; the documented default for this model is `medium`. Lower effort for quick turns is the lever to try first. Fast mode is not generally available on Opus 5.6.
- Not simply on at a block's start: changing effort mid-conversation can miss the prompt cache, so on a long conversation the first reply could be slower. Whether Usher can change it without restarting `claude` is unchecked.
- So a spike first: the same few questions from one repo at `medium` and `xhigh`, timed, and judged by you for quality.

**Later, longer handoffs for the others.** A message sent to another project just before a block could carry a line such as "I am away until 15:30: go as far as you can, and collect your questions into one list". It is worth trying by hand before building.

## 7. Did it help? After two weeks

| Measure | 15 to 29 December | Helped, if |
| --- | --- | --- |
| Blocks you started | 0 | 6 or more |
| Blocks that ran to their time, or within 15 minutes of it | none | At least half |
| Messages in a block that went to another repo | 44% of close-together messages | Under 10% |
| Blocks in which you opened the held rows | none | Under half |
| Waits over 2 minutes in which you used an offer | none | 1 in 4 or more |
| Median wait of all cards | 23 min | Not over 45 min |

The counts cannot say whether you felt less split, so the usher agent asks you once, at the end of the two weeks. **That answer outweighs the table.**

- Fewer than 3 blocks: take it out, "stay here" included, rather than improve it.
- Blocks used but offers not: keep the hold, drop the offers, and turn to speed.

The baseline holds Christmas and the two weeks after would hold New Year, so start counting on a normal working week.

## 8. Rejected

- **Only stop showing other cards in the queue.** The smallest change, but the queue is not where you pick.
- **"Not now" on every other card.** It misses cards that arrive later, and each would come back on its own rather than together.
- **Pause the other agents.** It loses their work time and protects nothing that holding does not.
- **Let urgent cards through, as a model judges them.** It puts a model in charge of what interrupts you, and one wrong guess breaks the block. `PLAN.md`'s rule 3 is that order is computed.
- **Start a block by itself, or suggest one, after several messages to one project.** The suggestion is an interruption. Reconsider if blocks help but are forgotten.
- **Ideas written by a model for each wait.** A cost on every turn, and most likely filler.
- **A separate focus page.** Another place to be; the project's own page is already the right one.
- **Fixed quiet hours.** Your work with Usher keeps no fixed hours.
