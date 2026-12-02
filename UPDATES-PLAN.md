# Taking up Usher's changes without a hand restart

A plan, not built. The user, 2026-12-02: "I want changes to usher to take effect quicker, ideally without me restarting the server by hand."

## 1. How it works today

**One process, plus a relay per session.** `scripts/start-hub.sh` moves `../usher-run` to `master` and runs `uv run usher` there. That process holds:

- the web server: uvicorn and FastAPI, plain HTTP. There are no websockets; htmx polls every 2 s (card page, overview, chat) and every 5 s (an open row's history).
- the `Hub`: sending, cards, tasks, "merge and close". The queue is never stored: `ordering.placed` works it out from the database on each request.
- the usher agent (`UsherAgent`, `SdkBrain`), whose `claude` is a child of the hub, as are the one-off calls for titles and PR drafts.
- an `SdkSession` per project and task, but not the session itself. Since 2026-12-01 each session's `claude` runs in a relay process of its own (`relay.py`) that outlives the hub.

**On disk.** In `usher.db`:

- projects: weight, state, session id, title, progress, and a task's branch
- cards, with `skipped_at` for skips and `snoozed_until` for "not now"
- the usher agent's chat and proposals
- settings: the focus, the standing note, the chat's model session, and the tasks being merged and closed
- the event log

Each relay keeps three things for the next hub: what `claude` said that no hub has acknowledged, the permission questions no hub answered, and a note from the last hub (the message awaiting an answer and the background agents at work). Transcripts are Claude Code's own.

**Only in memory:**

- which projects await an answer (rebuilt from the database at start)
- the open permission questions
- "asked while paused"
- the usher agent's turn in progress
- messages being handed to a session, and titles being written
- PR drafts and the transcript cache

**What a restart does.** You press Ctrl-C. The hub cancels sends and titles in flight, waits for git work and lets go of every relay. The usher agent's turn is cancelled. The port stays closed until you run `start-hub.sh` again. At start, the hub takes up every session still running in its relay, working or paused as it was; that has happened 20 times. A session whose relay is gone gets the "interrupted" card, which has happened 3 times. You restarted 17 times on 2026-12-01 and 4 times so far today.

| | After a restart |
| --- | --- |
| Running sessions, their background agents and shells | Run on in their relays and are taken up again |
| Cards, weights, focus, "not now", skips | Kept |
| The usher agent's chat | Kept, and its model session resumes. An answer in progress is lost, and the chat doesn't say so |
| Permission cards | Go stale; the relay asks again, which raises a new card |
| Open tabs | While the port is closed, polls fail and a click is lost without a word. Polling resumes afterwards, since htmx keeps polling through errors. The page's own script stays the old one until you reload, while the polled pieces come from the new templates |

**What needs a restart.** Everything, because `usher-run` is pinned to a commit on purpose:

| Change | Today |
| --- | --- |
| Templates, CSS, JS | A restart. Inside `usher-run` they would show at once, because Jinja re-reads a changed template and `static()` versions each file by its modification time. But `usher-run` only moves at a start, because templates and Python must match |
| Python: hub, queue, views, routes | A restart |
| The usher agent's prompt and tools | A restart. Its next turn then has them, in the same conversation, since `SdkBrain` passes both at each connect |
| `USHER_PROMPT`, session options, `relay.py` | A restart, and even then only sessions with a new relay get the change: new tasks, or a session whose relay ended. A relay runs the code it started with, for days |
| `usher.toml`, dependencies, schema | A restart (each is read, synced or migrated at start) |

## 2. The options

**Sessions that outlive a restart: already built.** The relays do it. I found three short gaps in the hand-over by reading the code; none has been seen live. Each would leave a project "working" forever, with Send off:

- The relay forgets a message once the SDK has queued it, not once the hub has handled it (`RelayTransport.read_messages` acknowledges as the SDK's reader takes the next one into its 100-message queue). A turn's result still in that queue when the hub stops is lost.
- `Hub.shutdown` cancels a message being handed over. If the relay is already up, the next hub waits for an answer to a message `claude` never got.
- The note saying which message awaits an answer reaches the relay just after the message is sent. If the hub stops between the two, the answer looks like a turn `claude` started on its own.

At a few restarts a day these are unlikely. With a restart after every merge, they should be fixed first.

**All state on disk: already done, apart from three small things.** Everything you see is in SQLite. A restart loses:

- the usher agent's answer in progress, with no note in the chat
- "asked while paused": the answer to a question you sent while background agents worked shows as progress instead of as a card
- PR drafts, which cost another 4 s model call

Each is a small fix.

**A supervisor that swaps the hub: the missing piece.** A small process holds port 8765 and runs the hub as its child, handing it the listening socket. It would use only the standard library. The hub already serves on a socket it opens itself and marks inheritable, so handing it over is easy. To update:

1. The old hub lets go of everything and exits.
2. The supervisor moves `usher-run` to `master`.
3. The new hub starts on the same socket.

A request in the gap isn't refused: it waits in the socket's queue until the new hub answers it. A poll or a click just takes a second or two longer. The gap is the new hub's start: 0.35 s of imports, plus `uv`, plus taking up the relays, and longer when dependencies change.

- **One hub at a time.** Two hubs would both attach to the relays, and the newer one wins. The hub cut off would read that as its sessions ending and raise "session stopped" cards. So the swap runs strictly in sequence, and a lock on the database makes any second hub wait.
- **A way back.** If the new hub isn't healthy within about 20 s, the supervisor moves `usher-run` back to the commit it ran before and starts that. A broken `master` must not take Usher down, because Usher is how you fix it. A hub that re-`exec`s itself would be simpler but would have no way back.
- **What triggers it.** The hub notices that `master` has moved past the commit it runs. Watching `master` catches "merge and close" and merges done by hand alike. It then asks the supervisor to swap at a quiet moment: no usher agent turn, no merge being checked, and no push or other request in flight.
- **Tabs keep their place.** Each page carries the commit that drew it, and each poll's answer carries the hub's. When they differ, the page reloads itself, but not while anything on it is being written; the overview already uses that rule to reload for a new row. The address already says where you are, and open rows and scroll positions would be kept in `sessionStorage`.
- **The supervisor itself** rarely changes. A change to it needs one restart by hand, as now.

**Frontend changes served fresh: no separate mechanism needed.** Templates and static files are already read fresh from `usher-run`. It's pinned because new templates in front of old Python break the page; that's how the column ended up under the card on 2026-12-01. With the swap, a page-only change costs the same second as any other. Skipping the restart for page-only commits isn't worth it, because templates read what the Python gives them.

**The usher agent picking up prompt and tool changes: it already does, after a restart.** Nothing needs building for it. The real gap is `USHER_PROMPT`, the text Usher adds for project sessions, which only reaches new relays. If that matters, each relay would report which version it runs. The hub would then restart an idle relay (no turn, and nothing in its task ledger) with the same session id, so the conversation goes on under the new prompt.

**In-process module reloading: not worth it.** The hub object, the closures in `create_app` and the SDK callbacks would keep the old functions. Reloaded enums would break `card.kind is Kind.REPLY` between old and new values. Half-old, half-new code is the mismatch `usher-run` exists to prevent. With state on disk and sessions in relays, a fresh process takes about a second and starts clean. For a preview hub, uvicorn's `--reload` (a new process on each file change) is a handy convenience, nothing more.

## 3. Recommendation

The items are in order and each can be a yes or a no. Item 2 needs item 1, and item 5 needs items 2 to 4. Items 1 to 3 give you updates with one click. Items 4 and 5 make them automatic.

1. **An exact hand-over when the hub stops.** About a day.
   - Hand queued messages to the relay before letting go.
   - Acknowledge a message to the relay only once the hub has handled it.
   - Leave the "awaiting an answer" note with the relay before sending, not after.
   - Have the relay say in its hello whether `claude` is mid-turn. A project taken up as "working" with nothing under way then gets a card instead of waiting forever.
   - Lock the database so only one hub can open it.
   - Add a chat note when the usher agent's answer was cut off, and keep "asked while paused" in the database.
2. **The supervisor, and a command to update.** About a day. `start-hub.sh` starts the supervisor, and `scripts/update-hub.sh` asks it to swap, with the health check and the way back described above. Ctrl-C stops both, as now.
   - Risk: a bug in the supervisor takes Usher down. Keep it tiny and test it against a fake hub.
   - Risk: going back means an older hub attaches to relays a newer one started. Add a protocol version to the relay's hello now, and keep the relay protocol readable in both directions.
3. **"Update" in the bar, and pages that reload themselves.** About half a day. The bar says when `master` is ahead of the running hub ("3 new commits · update"), and one click swaps. Tabs reload themselves on a new commit when nothing is being written.
4. **Migrations that can't half-apply.** About two hours.
   - Run each schema change in one transaction, numbered with `PRAGMA user_version`.
   - Copy `usher.db` before any swap that changes the schema.
   - Add a rule to `CLAUDE.md` that migrations only add. Old code reads columns by name and ignores new ones, so going back stays safe. Today's migrations already only add, and are safe to repeat.
5. **Update automatically when `master` moves.** Two to three hours. Swap at the first quiet moment, with a line in the bar ("Updated to abc123: …") and a setting to turn it off. `CLAUDE.md`'s "never restart the hub" then becomes "the hub updates itself after a merge".
6. **Optional: running sessions pick up a new `USHER_PROMPT`.** About half a day. Restart idle relays, keeping their session ids, when their options change.

Not recommended: in-process reloading, a separate live path for templates, and putting more state on disk beyond item 1's small pieces.

### Risks

| Risk | Where it comes from | Guard |
| --- | --- | --- |
| Lost sessions | The hand-over gaps above; an older hub, after going back, unable to read a newer relay | 1; a protocol version in the relay's hello (2) |
| Sessions running twice | Two hubs at once; a hub starting a second relay for a session whose relay is alive but slow to answer its 2 s probe (already possible today, but rare) | A strictly sequential swap and the database lock (1, 2) |
| Half-applied migrations | A crash during a migration; going back after one that doesn't only add | One transaction, `user_version`, a copy first, additive changes only (4) |
| A broken `master` | A commit that doesn't start | The health check and the way back (2) |
| A restart under your hands | An automatic swap while you type | Swap only when quiet; no reload while writing; requests wait in the socket's queue (3, 5) |
