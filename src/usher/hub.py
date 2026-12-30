"""The hub: one session per project, cards in, answers out.

All methods run on the event loop's thread. Store calls are synchronous, so a
method with no `await` in it is atomic with respect to every other task.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import statistics
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, cast

from usher import config, git, push, rules, tokens
from usher.agent import (
    Agent,
    Image,
    PermissionAsk,
    Session,
    SessionSpec,
    TurnResult,
    doing_line,
    images_note,
    split_replies,
)
from usher.cards import (
    Action,
    CardState,
    Kind,
    Permission,
    RunState,
    Status,
    project_status,
    transition,
)
from usher.db import CardRow, ProjectRow, QueuedRow, RuleRow, Store
from usher.ordering import Focus, Waiting, placed
from usher.views import free_colour, when

log = logging.getLogger("usher.hub")

EMPTY_REPLY = "_The agent ended its turn without a message._"
MERGE_RULE = "\n\n---\n\n"
TITLE_PROMPTS = 6  # the latest messages a title is written from

# "merge and close", typed as the whole of a message to a task: its session
# merges the branch, and Usher finishes the task once it has checked the merge.
MERGE_AND_CLOSE = re.compile(r"merge\s+(?:and|&)\s+close", re.IGNORECASE)
# The line the session ends its reply with when the merge went through.
MERGED_MARK = "[usher: merged]"
MERGE_AND_CLOSE_PROMPT = """\
Merge and close: merge this task's branch, `{branch}`, into the repo's main \
branch (main or master, whichever it uses), checked out at `{main}`. Do it as \
you would if asked to merge it: commit what is left here, bring the main branch \
into `{branch}` first and settle any conflicts here, run the project's checks, \
then merge in the main checkout.

Leave this worktree and the branch where they are. Once your turn ends, Usher \
checks that the main branch has every commit of `{branch}`, and only then \
removes this session, its worktree and the branch.

If anything stops you (conflicts you cannot settle, failing checks, changes in \
the main checkout in the way), stop without merging and say what went wrong. \
Usher then keeps the task.

Only if the branch is merged and nothing failed, end your reply with this line \
on its own:

{mark}"""
CLOSE_CUT_OFF = '"Merge and close" was cut off with it, so the task is kept.'
# The settings that keep the hub's sets of projects (Hub._kept).
CLOSING = "closing"
ASKED_WHILE_PAUSED = "asked_while_paused"
# The setting that keeps the grants of "usher may send" made in the hub
# (Hub.grant_send): {project: {"since": ..., "until": ... or None}}.
MAY_SEND = "usher_may_send"
# Seconds a stopping hub waits for messages on their way to reach their sessions.
HANDOVER_LIMIT = 15.0
# Idle compaction. Claude Code compacts a long conversation left idle in a
# terminal before its one-hour prompt cache expires, so the next message reads
# a summary instead of writing the whole conversation to the cache again; it
# does not in a session the SDK drives (docs/sdk-notes.md, Step 2 note 16). So
# the hub asks an idle session here to compact (`/compact`, note 17).
IDLE_COMPACT_MIN_TOKENS = 200_000  # the CLI's own threshold
IDLE_COMPACT_AFTER = 50 * 60.0  # seconds after the session's last call
CACHE_LIFE = 60 * 60.0  # the prompt cache's, from the last call that used it
CACHE_MARGIN = 2 * 60.0  # too near its end, and the compaction itself would miss it
COMPACTING = "compacting its conversation while idle, before its prompt cache expires"
CHECK_CUT_OFF = (
    '**Usher restarted while checking the merge for "merge and close"**, so the task '
    'is kept. If its branch is merged, "Merge and close" on this card finishes it; or reply '
    "to carry on."
)


class HubError(Exception):
    """A refusal to show the user, such as replying while a session is busy."""


@dataclass(frozen=True)
class ProjectView:
    project: ProjectRow
    status: Status
    waiting: int  # open cards, not counting those parked
    busy: bool  # a turn of yours is running, so an instruction would be refused
    parked: int = 0  # open cards set aside with "not now"
    # Its latest open card, set aside or not: what the agent last said to you,
    # for the line under "You said".
    card: CardRow | None = None
    # For the overview's pill, grouping and sorting: when its current work
    # started (Store.work_started), when its oldest card not set aside came,
    # whether one of those asks permission, and where its first card is in
    # the queue (0: the next card; None: none in the queue).
    started_at: float | None = None
    oldest_at: float | None = None
    asks: bool = False
    place: int | None = None
    # Its cards out of their place in the queue, for "bring back now".
    aside: tuple[Aside, ...] = ()
    # How the overview page shows it (Hub.overview): "row", in full; or, for
    # a repo's own session with nothing for you, "compact", one line.
    show: Literal["row", "compact"] = "row"
    # While it works: the tool call it started last, in a few words.
    doing: str = ""
    # Messages held for it until its turn ends (Hub.send), oldest first.
    held: tuple[QueuedRow, ...] = ()
    # Whether Stop would stop it now (Hub.can_stop), and whether a stop is
    # on its way (Hub.is_stopping).
    stoppable: bool = False
    stopping: bool = False
    # Whether the usher agent may send to it with no click, and until when.
    grant: Grant | None = None
    # Whether another project is in focus, so the overview folds it away.
    outside: bool = False


@dataclass(frozen=True)
class Grant:
    """ "Usher may send": the usher agent may send to a session with no click
    (`Hub.grant_send`). One on a repo covers its tasks, as the focus does."""

    project: str  # the project it was granted on: this one, or the repo of a task
    until: float | None  # None: until taken back, or a task's until it ends
    lasting: bool = False  # kept in usher.toml, as `usher_may_send = true`
    task: bool = False  # granted on a task, so it ends with it

    def span(self, now: float) -> str:
        """How long it lasts, in a few words: "until 15:00"."""
        if self.until is not None:
            return f"until {when(self.until, now)}"
        if self.task:
            return "until the task ends"
        return "until taken back" + (", kept in usher.toml" if self.lasting else "")


@dataclass(frozen=True)
class Outgoing:
    """A message as it goes to a session, after what was held for it."""

    shown: str  # as the overview, the events and the title see it
    prompt: str  # as the session gets it: each part the usher agent sent headed
    images: list[Image]
    # Whether the usher agent sent all of it, with no click: then it answers
    # no card, which stays for the user, and the session's next reply joins it.
    usher_only: bool


@dataclass(frozen=True)
class Aside:
    """An open card out of its place in the queue, which bringing it back
    would change, and when it comes back by itself. `why` is "not now" (set
    aside until `back_at`), "skipped" (it comes up after `ahead` other cards)
    or "held" (another project is in focus: out until the block ends, at
    `back_at`)."""

    card: CardRow
    why: str
    back_at: float | None = None
    ahead: int = 0


@dataclass(frozen=True)
class FocusState:
    """A focus block: staying on one repo, its tasks included, for a set time,
    while everything else is held (FOCUS-PLAN.md)."""

    project: str
    since: float
    until: float
    by: str  # "you" or "usher"
    why: str = ""


@dataclass(frozen=True)
class BlockOver:
    """The focus block that ended last, until you put it away: what came in
    from other projects meanwhile and still waits, oldest first."""

    project: str
    since: float
    until: float
    cards: tuple[CardRow, ...]


@dataclass(frozen=True)
class Queued:
    card: CardRow
    reason: str  # why it is where it is, as `ordering.placed` says


BLOCK = 90.0  # minutes: a focus block, unless you say how long
BLOCK_MOST = 240.0  # minutes: hiding everything else for longer is too much
BLOCK_NEWS = 12 * 3600.0  # seconds: how long a block that ended is still news
SNOOZES = (("5 min", 5), ("1 hour", 60), ("1 day", 24 * 60))  # "not now", in minutes
# What a permission card asked, in an event, at most.
ASKED_LIMIT = 300


@dataclass(frozen=True)
class Allowed:
    """What "Always allow in this repo" did: the rules it kept for `repo`,
    whether they cover the request it answered (else it was allowed once),
    and how many other questions waiting in the repo they answered too."""

    repo: str
    rules: tuple[str, ...]
    covers: bool
    others: int


class Hub:
    def __init__(
        self,
        store: Store,
        agent: Agent,
        project_names: Iterable[str],
        clock: Callable[[], float] = time.time,
        config: Path | None = None,
        idle_compaction: bool = False,
        last_call: Callable[[str], tokens.LastCall | None] = tokens.last_call,
        may_send: Iterable[str] = (),
    ) -> None:
        self.store = store
        self.agent = agent
        self.clock = clock
        self.config = config  # usher.toml, which `add_repo` adds to
        # The repos usher.toml marks `usher_may_send = true` (Hub.grant_send).
        self._may_send = set(may_send)
        # Whether to compact an idle session before its cache expires
        # (usher.toml's idle_compaction), and how a session's latest call is
        # read, by its id, from its transcript.
        self.idle_compaction = idle_compaction
        self._last_call = last_call
        self._compacting: set[str] = set()  # projects whose session compacts
        self._idle_timers: dict[str, asyncio.TimerHandle] = {}
        self._arming: set[asyncio.Task[None]] = set()
        # Sessions being checked for an old prompt, model or Claude Code, to start again
        # (`_refresh`).
        self._refreshing: set[asyncio.Task[str | None]] = set()
        self._names = list(project_names)
        # Then the tasks started from those projects, in the order they began.
        self._names += [t.name for t in store.tasks() if t.repo in self._names]
        self._sessions: dict[str, Session] = {}
        self._titling: set[asyncio.Task[None]] = set()
        # Tasks closed with their work merged, having worktree and branch removed.
        self._finishing: set[asyncio.Task[None]] = set()
        # Sessions found running on at start, for `reattach` to take up.
        self._reattach: list[str] = []
        # Of those, the ones whose answer the hub awaited as it started, until
        # it comes or a new message is sent: only these can have lost theirs.
        self._awaited_at_start: set[str] = set()
        # Projects whose latest message has not been answered yet.
        self._working: set[str] = set()
        # Projects asked to stop, until the stopped turn ends, and by whom
        # ("you" or "usher").
        self._stops: dict[str, str] = {}
        # The tool call each session started last in the turn under way, in a
        # few words (agent.doing_line), until the turn ends. Kept only here: a
        # session taken up after a restart says it again as it goes on.
        self._doing: dict[str, str] = {}
        self._idle = asyncio.Event()
        self._idle.set()
        self._deliveries: set[asyncio.Task[None]] = set()
        self._waiting: dict[int, asyncio.Future[Permission]] = {}
        # Both kept in the database, as a session's turn outlives a restart.
        # Projects sent a message while paused, until the turn that answers it.
        self._asked_while_paused: set[str] = self._kept(ASKED_WHILE_PAUSED)
        # Tasks told to "merge and close", until the turn that answers it is
        # checked.
        self._closing: set[str] = self._kept(CLOSING)
        self.stopping = False
        self._give_colours()  # to projects new in usher.toml, or from before colours

    def _give_colours(self) -> None:
        """Give each project with no colour yet one of its own, kept for
        good: a project's colour is how you know whose work is on screen, so
        nothing (a repo added, a task finished) ever changes it. A new one
        gets the colour the fewest live projects have. Given in the order of
        `names`, so a database from before colours keeps the ones it showed."""
        rows = [p for n in self._names if (p := self.store.project(n)) is not None]
        taken = [p.colour for p in rows if p.colour is not None]
        for p in rows:
            if p.colour is None:
                colour = free_colour(taken)
                self.store.set_colour(p.name, colour)
                taken.append(colour)

    def _kept(self, key: str) -> set[str]:
        """A set of project names kept in the database's settings."""
        found = self.store.setting(key)
        return {str(n) for n in cast("list[Any]", found)} if isinstance(found, list) else set()

    def _keep(self, key: str, names: set[str]) -> None:
        self.store.set_setting(key, sorted(names) or None)

    # Startup and shutdown

    def recover(self) -> None:
        """Sort out what the last hub left mid-flight.

        A session whose relay still runs went on without the hub: it is taken
        up again by `reattach`, still working if it was, and its turn ends as
        if the hub had never stopped. A session that is gone and was working
        gets a reply card saying its turn was interrupted; replying resumes it.
        An open permission card goes stale either way: the hub that would have
        answered is gone, and a relay asks its question again of the next hub,
        which raises a new card for it.

        A task told to "merge and close" whose turn runs on is still to be
        closed when that turn ends. Otherwise it is kept, and its card says
        so: its session stopped mid-turn, or its turn had ended and the hub
        stopped while checking the merge. A session idles in its relay between
        turns, so one still running may well have finished that turn.
        """
        now = self.clock()
        closing, asked = set(self._closing), set(self._asked_while_paused)
        self._closing.clear()
        self._asked_while_paused.clear()
        for p in self.projects():
            waiting = [c for c in self.store.open_cards(p.name) if c.kind is Kind.PERMISSION]
            for card in waiting:
                self._finish(card, CardState.STALE, None, now)
            working = p.state is RunState.WORKING
            if self.agent.still_running(p.path):
                self._reattach.append(p.name)
                self.store.log(p.name, "session_running_on", {"state": p.state.value}, now)
                if working:  # its turn runs on, and is still to be answered as it was
                    self._closing |= {p.name} & closing
                    self._asked_while_paused |= {p.name} & asked
            elif working:
                body = interrupted_body(waiting, p.progress, p.name in closing)
                self._add_reply(p.name, body, now)
                self.store.set_state(p.name, RunState.IDLE)
                self.store.log(p.name, "turn_interrupted", {"waiting_cards": len(waiting)}, now)
            if p.name in closing and not working:  # stopped while its merge was being checked
                self._add_reply(p.name, CHECK_CUT_OFF, now)
        self._keep(CLOSING, self._closing)
        self._keep(ASKED_WHILE_PAUSED, self._asked_while_paused)
        self.store.log(None, "hub_started", {"projects": self._names}, now)

    async def reattach(self) -> None:
        """Take up the sessions `recover` found running on. Call it once the
        event loop runs, before anything is sent."""
        for name in self._reattach:
            p = self.store.project(name)
            # A message in flight, unless it is paused: then only its own
            # background work is running, and the turn its end brings,
            # the session's own, ends the work as before the restart. A
            # message sent while paused is in flight too.
            awaited = p is not None and (p.progress is None or name in self._asked_while_paused)
            if p is not None and p.state is RunState.WORKING and awaited:
                self._working.add(name)
                self._awaited_at_start.add(name)
                self._idle.clear()
            await self._session(name).attach()
        for name in self._reattach:  # left at rest, it may be due to compact
            self._arm_idle_compaction(name)
            # and its `claude` may have been started with a prompt from
            # before this hub's, or a model usher.toml has since changed.
            self._refresh_if_stale(name)
        self._reattach.clear()

    async def shutdown(self) -> None:
        """Let go of every session. Each runs on in its relay, so the next
        start takes it up again, turns, background work and all. Projects
        that were working stay `working` in the database meanwhile.

        A message on its way to its session goes on to it first, so the
        session answers it, for the next hub; else that hub would wait for an
        answer that never comes."""
        self.stopping = True
        for name in list(self._idle_timers):
            self._disarm(name)
        for task in self._arming | self._refreshing:
            task.cancel()
        await asyncio.gather(*self._arming, *self._refreshing, return_exceptions=True)
        if self._deliveries:
            await asyncio.wait(self._deliveries, timeout=HANDOVER_LIMIT)
        for task in self._deliveries | self._titling:
            task.cancel()
        await asyncio.gather(*self._deliveries, *self._titling, return_exceptions=True)
        await asyncio.gather(*self._finishing, return_exceptions=True)  # a few git commands
        await asyncio.gather(*(s.detach() for s in self._sessions.values()), return_exceptions=True)
        self._sessions.clear()

    async def drain(self) -> None:
        """Wait until every project's latest message has been answered, its
        title written, and any closed task finished."""
        while self._deliveries or self._working or self._titling or self._finishing:
            pending = (*self._deliveries, *self._titling, *self._finishing)
            await asyncio.gather(*pending, return_exceptions=True)
            await self._idle.wait()

    def clear_closed_work(self) -> None:
        """Clear the rows of projects whose last card was closed before closing
        cleared them, as for a database from before it did. Run at start."""
        now = self.clock()
        for p in self.projects():
            last = self.store.last_card(p.name)
            closed = p.last_instruction and last is not None and last.state is CardState.CLOSED
            if closed and self._clear_if_done(p.name, now) and p.repo is not None:
                self._finish_if_merged(p.name)

    def backfill_titles(self) -> None:
        """Title the projects that have messages but no title yet, as for a
        database from before titles. Needs the running event loop."""
        for p in self.projects():
            if not p.title and p.last_instruction:
                self._retitle(p.name)

    # Reading

    @property
    def names(self) -> list[str]:
        """The projects' names: those in usher.toml in its order (with those
        added since the hub started), then tasks."""
        return list(self._names)

    def projects(self) -> list[ProjectRow]:
        return [p for p in self.store.projects() if p.name in self._names]

    def project(self, name: str) -> ProjectRow:
        p = self.store.project(name)
        if p is None or name not in self._names:
            raise HubError(f"There is no project called {name!r}.")
        return p

    def queue(self) -> list[CardRow]:
        return [q.card for q in self.queued()]

    def queued(self) -> list[Queued]:
        """The cards in the queue, next first, each with why it is there."""
        cards, waiting, window = self._for_queue()
        placing = placed(waiting, self.clock(), window)
        return [Queued(cards[p.card.card_id], p.reason) for p in placing]

    def aside(self) -> list[Aside]:
        """Open cards that bringing back would put back in their place: those
        set aside with "not now", the soonest back first, then skipped ones
        that would come up sooner if they had not been skipped; and, while a
        project is in focus, every card of the others."""
        now = self.clock()
        focus = self.focus()
        cards, waiting, window = self._for_queue()
        order = [p.card.card_id for p in placed(waiting, now, window)]
        found = [Aside(c, "not now", back_at=c.snoozed_until) for c in self.parked()]
        for w in waiting:
            if (w.snoozed_until or 0.0) > now:
                continue
            if w.card_id not in order:
                back = focus.until if focus is not None else None
                found.append(Aside(cards[w.card_id], "held", back_at=back))
                continue
            if w.skipped_at is None:
                continue
            unskipped = [replace(x, skipped_at=None) if x is w else x for x in waiting]
            ahead = order.index(w.card_id)
            if [p.card.card_id for p in placed(unskipped, now, window)].index(w.card_id) < ahead:
                found.append(Aside(cards[w.card_id], "skipped", ahead=ahead))
        return found

    def _for_queue(self) -> tuple[dict[int, CardRow], list[Waiting], Focus | None]:
        """The open cards, as the queue sees them, and the focus's window."""
        focus = self.focus()
        rows = {p.name: p for p in self.projects()}
        cards = {c.id: c for c in self.store.open_cards() if c.project in rows}
        waiting = [
            Waiting(
                c.id,
                rows[c.project].weight,
                c.created_at,
                c.skipped_at,
                c.snoozed_until,
                focus is not None and in_focus(rows[c.project], focus),
            )
            for c in cards.values()
        ]
        window = Focus(focus.until) if focus is not None else None
        return cards, waiting, window

    def parked(self) -> list[CardRow]:
        """Open cards set aside with "not now", the soonest back first."""
        now = self.clock()
        names = set(self._names)
        cards = [
            c
            for c in self.store.open_cards()
            if c.project in names and c.snoozed_until is not None and c.snoozed_until > now
        ]
        return sorted(cards, key=lambda c: c.snoozed_until or 0.0)

    def focus(self) -> FocusState | None:
        """The focus, if there is one and its time is not up."""
        found = self.store.setting("focus")
        if not isinstance(found, dict):
            return None
        f = cast("dict[str, Any]", found)
        until = f.get("until")
        # One with no end, from before every focus had one, is over.
        if not isinstance(until, int | float) or until <= self.clock():
            return None
        return FocusState(
            str(f.get("project")),
            float(f.get("since") or 0.0),
            float(until),
            str(f.get("by") or "you"),
            str(f.get("why") or ""),
        )

    def in_focus(self, project: str) -> bool:
        """Whether a focus block runs, and covers this project."""
        focus = self.focus()
        p = self.store.project(project)
        return focus is not None and p is not None and in_focus(p, focus)

    def block_over(self) -> BlockOver | None:
        """The last focus block, once it has ended and until you put it away
        (`see_block`), with the other projects' cards that came during it and
        still wait: what was held arrives as one batch."""
        f = self._last_block()
        now = self.clock()
        if f is None or f.get("seen") or not now - BLOCK_NEWS < f["until"] <= now:
            return None
        block = FocusState(str(f["project"]), float(f["since"]), float(f["until"]), "you")
        others = {p.name for p in self.projects() if not in_focus(p, block)}
        parked = {c.id for c in self.parked()}
        came = [
            c
            for c in self.store.open_cards()
            if c.project in others
            and c.id not in parked
            and block.since <= c.created_at <= block.until
        ]
        came.sort(key=lambda c: c.created_at)
        return BlockOver(block.project, block.since, block.until, tuple(came))

    def _last_block(self) -> dict[str, Any] | None:
        """The focus setting as it is kept: the block that runs, or the last."""
        found = self.store.setting("focus")
        if not isinstance(found, dict):
            return None
        f = cast("dict[str, Any]", found)
        return f if isinstance(f.get("until"), int | float) else None

    def turn_range(self, project: str) -> tuple[float, float] | None:
        """How many minutes this repo's turns usually take, from your message
        to its card: the middle half of the latest ones. None with too few."""
        repo = self.repo_of(project)
        names = [p.name for p in self.store.projects() if repo in (p.name, p.repo)]
        took = self.store.turn_lengths(names)
        if len(took) < 4:
            return None
        low, _, high = statistics.quantiles(took, n=4)
        return low / 60, high / 60

    def next_card(self, project: str | None = None) -> CardRow | None:
        """The first card in the queue, or the first of one project's cards."""
        queue = [c for c in self.queue() if project is None or c.project == project]
        return queue[0] if queue else None

    def card_after(self, card_id: int | None) -> CardRow | None:
        """The card after this one in the queue, and after the last the first
        again. The first, too, for a card not in the queue: answered, set
        aside, or held by a focus block. It only looks; nothing is moved."""
        queue = self.queue()
        place = next((i for i, c in enumerate(queue) if c.id == card_id), -1)
        return queue[(place + 1) % len(queue)] if queue else None

    def card_for(self, project: str) -> CardRow | None:
        """The card a project's row and its links open: its first in the
        queue, else one held back while another project is in focus, which
        its row still counts as waiting. Never one set aside with "not
        now"."""
        card = self.next_card(project)
        if card is not None:
            return card
        parked = {c.id for c in self.parked()}
        return next((c for c in self.store.open_cards(project) if c.id not in parked), None)

    def overview(self) -> list[ProjectView]:
        """A row per project, but not for a task whose work was closed: closing
        its last card clears it, and its cards are among the old ones. Its
        worktree stays; a card from it, should its session go on, brings the row
        back.

        A repo's own session is always here, tasks or not, since it is the one
        session that works in the repo's own folder, and its row is where work
        is sent there. The page shows it in full while it is at work, has
        failed or has a card, set aside or not; otherwise its `show` is
        "compact", one line."""
        views: list[ProjectView] = []
        counts = self.store.open_counts()
        cards = self.store.open_cards()
        latest = {c.project: c for c in cards}  # by id, so the last wins
        parked: dict[str, int] = {}
        parked_ids: set[int] = set()
        for card in self.parked():
            parked[card.project] = parked.get(card.project, 0) + 1
            parked_ids.add(card.id)
        waiting_cards: dict[str, list[CardRow]] = {}
        for card in cards:
            if card.id not in parked_ids:
                waiting_cards.setdefault(card.project, []).append(card)
        place: dict[str, int] = {}
        for i, card in enumerate(self.queue()):
            place.setdefault(card.project, i)
        out_of_place: dict[str, list[Aside]] = {}
        for a in self.aside():
            out_of_place.setdefault(a.card.project, []).append(a)
        started = self.store.work_started()
        held: dict[str, list[QueuedRow]] = {}
        for q in self.held():
            held.setdefault(q.project, []).append(q)
        grants = self.grants()
        focus = self.focus()
        for p in self.projects():
            aside = parked.get(p.name, 0)
            waiting = counts.get(p.name, 0) - aside
            if p.closed and not waiting and not aside and p.state is not RunState.WORKING:
                continue
            status = project_status(p.state, waiting)
            busy = self.is_working(p.name)
            mine = waiting_cards.get(p.name, [])
            views.append(
                ProjectView(
                    p,
                    status,
                    waiting,
                    busy,
                    aside,
                    latest.get(p.name),
                    started_at=started.get(p.name),
                    oldest_at=min((c.created_at for c in mine), default=None),
                    asks=any(c.kind is Kind.PERMISSION for c in mine),
                    place=place.get(p.name),
                    aside=tuple(out_of_place.get(p.name, ())),
                    doing=self._doing.get(p.name, "")
                    if status is Status.WORKING or p.name in self._compacting
                    else "",
                    held=tuple(held.get(p.name, ())),
                    stoppable=self.can_stop(p.name),
                    stopping=self.is_stopping(p.name),
                    grant=grants.get(p.name) or (grants.get(p.repo) if p.repo else None),
                    outside=focus is not None and not in_focus(p, focus),
                )
            )
        for i, v in enumerate(views):
            # Nothing for you: idle, with no card set aside, and not paused
            # (its progress says what it said while background work runs),
            # and nothing held for it.
            quiet = v.status is Status.IDLE and not v.parked and v.project.progress is None
            quiet = quiet and not v.held
            if v.project.repo is None and quiet:
                views[i] = replace(v, show="compact")
        return views

    def can_stop(self, project: str) -> bool:
        """Whether Stop would stop the project's session now (`stop`)."""
        try:
            self._check_stoppable(project)
        except HubError:
            return False
        return True

    def is_stopping(self, project: str) -> bool:
        """Whether the project was asked to stop and its stopped turn has
        not ended yet."""
        return project in self._stops

    def is_working(self, project: str) -> bool:
        """Whether a turn of yours runs, or the hub's own compaction: a
        message sent meanwhile is held until it ends."""
        return project in self._working or project in self._compacting

    def quiet(self) -> bool:
        """Whether nothing is under way that a restart would cut short: a
        message being handed to a session (or waiting for it to start), a
        title being written, a task being finished or its merge checked.
        Sessions' turns do not count: they run on in their relays."""
        busy = self._deliveries or self._titling or self._finishing
        return not busy and not any(s.sending() for s in self._sessions.values())

    def is_waiting_for(self, card_id: int) -> bool:
        """Whether a session is still waiting on this permission card."""
        future = self._waiting.get(card_id)
        return future is not None and not future.done()

    # Commands

    def send(
        self, project: str, text: str, images: Sequence[Image] = (), heading: str = ""
    ) -> bool:
        """Send an instruction from the overview. It answers the project's open
        reply card, if any, since the session moves on from it. `heading` goes
        before it to the session alone, as USHER_SENT does for what the usher
        agent sends with no click; the overview shows the instruction. Such a
        message answers no card: the card stays for the user, and the
        session's next reply joins it.

        While a turn of yours runs, the message is held instead, and goes
        when the turn ends (`queued`); returns whether it was held. What is
        held goes with the next message sent, before it."""
        self.project(project)
        text = text.strip()
        if not text and not images:
            raise HubError("Write an instruction first.")
        if self._holds(project, text):
            self._hold(project, text, images, heading)
            return True
        self._check_free(project)
        closes = self._closes(project, text)
        self._send_now(project, text, images, closes, heading)
        return False

    def _send_now(
        self,
        project: str,
        text: str,
        images: Sequence[Image] = (),
        closes: bool = False,
        heading: str = "",
    ) -> None:
        """Send it, after what is held for the session, answering its open
        reply card, if any, unless the usher agent sent all of it."""
        out = self._with_held(project, text, images, heading) if not closes else None
        if out is not None:
            text, images = out.shown, out.images
        now = self.clock()
        for card in self.store.open_cards(project):
            if card.kind is Kind.REPLY and not (out is not None and out.usher_only):
                transition(card.kind, card.state, Action.SUPERSEDE)
                self._finish(card, CardState.ANSWERED, _said(text, images), now)
        prompt = out.prompt if out is not None else None
        yours = out is None or not out.usher_only
        self._deliver(project, text, images, closes=closes, prompt=prompt, yours=yours)

    def held(self, project: str | None = None) -> list[QueuedRow]:
        """The messages held for a session until its turn ends, oldest first:
        one project's, or every one's."""
        names = set(self._names)
        return [q for q in self.store.queued(project) if q.project in names]

    def take_back(self, queued_id: int) -> QueuedRow:
        """Take a held message back, to edit or drop: it is not sent. Returns
        it, for its words to go back in a box."""
        q = self.store.queued_message(queued_id)
        if q is None or q.state != "queued":
            raise HubError("That message is not held any more: it was sent or taken back.")
        now = self.clock()
        self.store.set_queued([q.id], "taken back", now)
        self.store.log(q.project, "queued_taken_back", {"text": _said(q.text, q.images)}, now)
        return q

    def send_held(self, project: str) -> None:
        """Send what is held for a session now, as when a turn of yours
        ended in an error, or the hub restarted, and so it was not sent."""
        if not self.held(project):
            raise HubError(f"Nothing is held for {project}.")
        self._check_free(project)
        self._send_now(project, "")

    def _holds(self, project: str, text: str) -> bool:
        """Whether a message to the project is to be held: while a turn of
        yours runs. Not "merge and close", which waits for its card. One the
        usher agent sends with no click is held as yours is: its line in the
        chat and the row's list of what is held show it."""
        if self.stopping or not self.is_working(project):
            return False
        if is_merge_and_close(text):
            raise HubError(f'{project} is still working. Say "merge and close" when its turn ends.')
        return True

    def _hold(self, project: str, text: str, images: Sequence[Image], heading: str = "") -> None:
        now = self.clock()
        kept = [(i.media_type, i.data) for i in images]
        self.store.add_queued(project, text, kept, now, heading)
        payload: dict[str, Any] = {"text": _said(text, images)}
        if heading:
            payload["by"] = "usher"
        self.store.log(project, "message_queued", payload, now)

    def _with_held(
        self, project: str, text: str, images: Sequence[Image], heading: str = ""
    ) -> Outgoing:
        """`text` and `images`, headed with `heading` for the session, after
        the messages held for the project, which go with them, oldest first,
        each set apart from the next as folded cards are, and each the usher
        agent sent headed as it was."""
        held = self.store.queued(project)
        parts = [(q.text, q.heading) for q in held]
        if text or images:
            parts.append((text, heading))
        if held:
            now = self.clock()
            self.store.set_queued([q.id for q in held], "sent", now)
            self.store.log(project, "queued_sent", {"messages": len(held)}, now)
        held_images = [Image(media_type, data) for q in held for media_type, data in q.images]
        return Outgoing(
            shown=MERGE_RULE.join(t for t, _ in parts if t),
            prompt=MERGE_RULE.join(_headed(t, h) for t, h in parts if t or h),
            images=held_images + list(images),
            usher_only=bool(parts) and all(h for _, h in parts),
        )

    def _flush_held(self, project: str) -> None:
        """The turn that answered your message ended: send what was held for
        the session meanwhile, before a card asks you for it."""
        if self.stopping or self.is_working(project) or not self.store.queued(project):
            return
        self._send_now(project, "")

    def act(
        self,
        card_id: int,
        action: Action,
        text: str = "",
        images: Sequence[Image] = (),
        by: str = "",
    ) -> None:
        """Answer a card as its button does. A reply's event says what sent
        it when it was not typed (`by`: "button" for "Merge and close"), or
        "suggestion" when it is one of the replies the card offered, so how
        Usher is used can tell them from typing."""
        card = self.store.card(card_id)
        if card is None:
            raise HubError("There is no such card.")
        step = transition(card.kind, card.state, action)
        if action is Action.ALLOW_REPO:
            raise HubError("Say which rule to keep for the repo first.")
        now = self.clock()
        if step.send:
            text = text.strip()
            if not text and not images:
                raise HubError("Write a reply first.")
            if not by and not images and text in card.replies:
                by = "suggestion"
            if self._holds(card.project, text):
                self._finish(card, step.state, _said(text, images), now, by)
                self._hold(card.project, text, images)
                return
            self._check_free(card.project)
            closes = self._closes(card.project, text)
            prompt: str | None = None
            if not closes:
                out = self._with_held(card.project, text, images)
                text, images, prompt = out.shown, out.images, out.prompt
            self._finish(card, step.state, _said(text, images), now, by)
            self._deliver(card.project, text, images, closes=closes, prompt=prompt)
        elif step.requeue:
            self.store.skip_card(card.id, now)
            self.store.log(card.project, "card_skipped", {"card": card.id}, now)
        elif step.permission is not None:
            future = self._waiting.get(card.id)
            if future is None or future.done():
                self._finish(card, CardState.STALE, None, now)
                raise HubError("The session is no longer waiting for this permission.")
            self._finish(card, step.state, step.permission.value, now)
            future.set_result(step.permission)
        else:
            self._finish(card, step.state, None, now)
            closed = action is Action.CLOSE and self._clear_if_done(card.project, now)
            if closed and self.project(card.project).repo is not None:
                self._finish_if_merged(card.project)

    async def stop(self, project: str, by: str = "you") -> None:
        """Stop a session at work, as Esc does in Claude Code, when its work
        goes the wrong way: its turn ends where it is, and the background
        work it started (agents, workflows, shells, monitors) stops with it
        (docs/sdk-notes.md, Step 2 note 18). The turn's end raises a card
        saying so (`_turn_stopped`), and the session waits for your word.
        What is held for it stays held, and goes only when you send it or
        your reply takes it along: a stop is for changing course. Works for a
        session that outlived a restart too, as its relay passes the stop on.
        `by`: "you", or "usher" for the usher agent."""
        session = self._check_stoppable(project)
        if project in self._stops:
            return  # on its way already, as when Esc is pressed twice
        self._stops[project] = by
        self.store.log(project, "turn_stopped", {"by": by}, self.clock())
        try:
            asked = await session.stop()
        except Exception as e:
            self._stops.pop(project, None)
            log.exception("%s: could not stop the session", project)
            raise HubError(f"Could not stop {project}: {e or type(e).__name__}") from None
        if not asked:
            self._stops.pop(project, None)
            raise HubError(f"{project}'s session is not running here, so there is nothing to stop.")

    def _check_stoppable(self, project: str) -> Session:
        """The session to stop, if Stop would stop it: one at work (a turn of
        yours or its own, or its background work), running here. Not the
        hub's own compaction, nor the check of a merge."""
        p = self.project(project)
        if self.stopping:
            raise HubError("The hub is shutting down.")
        if project in self._compacting:
            raise HubError(
                f"Usher is compacting {project}'s conversation while it is idle; it has "
                "nothing to stop."
            )
        if not self.is_working(project) and p.state is not RunState.WORKING:
            raise HubError(f"{project} is not working, so there is nothing to stop.")
        if project in self._closing and p.state is not RunState.WORKING:
            raise HubError(f'Usher is checking {project}\'s merge for "merge and close".')
        session = self._sessions.get(project)
        if session is None:
            raise HubError(f"{project}'s session is not running here, so there is nothing to stop.")
        return session

    async def start_task(
        self,
        project: str,
        text: str,
        images: Sequence[Image] = (),
        heading: str = "",
        model: str | None = None,
    ) -> str:
        """Start `text` as a task: a branch and a worktree of the project's
        repo, beside its main checkout in `<repo>_worktrees/`, with a session of
        its own, on `model` or else its repo's. A task started from a task
        belongs to the same repo. Returns the task's name. `heading`: as for
        `send`."""
        origin = self.project(project)
        repo = self.project(origin.repo or origin.name)
        text = text.strip()
        if not text:  # its words name the branch, so images alone will not do
            raise HubError("Write the task's first instruction first.")
        if model is not None:
            model = checked_model(model)
        main = await git.main_checkout(repo.path)
        if main is None:
            raise HubError(f"{repo.path} is not in a git repository.")
        home = main.parent / f"{main.name}_worktrees"
        slug = task_slug(text)
        for n in range(1, 100):
            branch = slug if n == 1 else f"{slug}-{n}"
            name = f"{repo.name}-{branch}"
            free = self.store.project(name) is None and not (home / branch).exists()
            if free and not await git.branch_exists(repo.path, branch):
                break
        else:
            raise HubError(f"No free name for a task like {slug!r}.")
        path = home / branch
        ok, out = await git.run(repo.path, "worktree", "add", "-b", branch, str(path))
        if not ok:
            raise HubError(f"Could not make the worktree: {out.strip()}")
        self.store.add_task(name, path, model or repo.model, repo.weight, repo.name, branch)
        self.store.log(name, "task_started", {"repo": repo.name, "branch": branch}, self.clock())
        self._names.append(name)
        self._give_colours()
        self.send(name, text, images, heading)
        return name

    def set_model(self, project: str, model: str) -> str:
        """Put a repo or a task on `model`, as the user asked the usher agent:
        a repo's in usher.toml (its tasks on its model follow it), a task's
        in the database, for as long as it lives. A session running on
        another starts again on it, resuming, once it is at rest
        (`_refresh_if_stale`). Says what it did."""
        p = self.project(project)
        model = checked_model(model)
        if p.model == model:
            return f"{project} is on {model} already."
        if p.repo is None:
            if self.config is None:
                raise HubError("This hub has no usher.toml to keep a repo's model in.")
            try:
                config.set_model(self.config, project, model)
            except config.ConfigError as e:
                raise HubError(f"Could not set it in usher.toml: {e}") from None
        followers = [t.name for t in self.store.tasks() if t.repo == project and t.model == p.model]
        self.store.set_model(project, model)
        self.store.log(project, "model_set", {"model": model, "was": p.model}, self.clock())
        for name in [project, *followers]:
            self._refresh_if_stale(name)
        where = "in usher.toml" if p.repo is None else "for this task"
        also = f", and its tasks on {p.model} with it ({', '.join(followers)})" if followers else ""
        return (
            f"{project} is on {model} now ({where}){also}. A session running on {p.model} "
            "starts again on it, resuming its conversation, once it is idle."
        )

    async def add_repo(self, folder: str, name: str = "") -> str:
        """Add a repo, as a [[project]] table in usher.toml does: a session of
        its own in `folder` (sent nothing yet), a row on the overview, and
        tasks of its own. The table is added to usher.toml, so the repo is
        there after a restart. `name` is the folder's name if left empty.
        Returns its name."""
        if self.config is None:
            raise HubError("This hub was started with no usher.toml to add a repo to.")
        raw = folder.strip()
        path = _folder(raw)
        if await git.main_checkout(path) is None:
            raise HubError(f"{raw} is not in a git repository.")
        name = name.strip() or config.name_for(path)
        if not config.NAME_PATTERN.match(name):
            raise HubError("A name may use only letters, digits, '-' and '_'.")
        if name in self._names:
            raise HubError(f"There is already a project called {name}. Give it another name.")
        known = self.store.project(name)
        if known is not None and known.repo is not None:
            raise HubError(f"{name} was a task's name. Give it another name.")
        # A repo's folder, or a task's worktree: a second session there
        # would work on the same files.
        same = next((p for p in self.projects() if p.path == path), None)
        if same is not None:
            raise HubError(f"{raw} is already here, as {same.name}.")
        project = config.ProjectConfig(name, path, config.DEFAULT_MODEL, config.DEFAULT_WEIGHT)
        try:
            config.add_project(self.config, project)
        except config.ConfigError as e:
            raise HubError(f"Could not add it to usher.toml: {e}") from None
        # As a start would with it in usher.toml: a repo listed there once
        # before keeps its weight and its session.
        self.store.sync_projects([project])
        # After the repos, before the tasks, where a restart would put it.
        repos = sum(1 for n in self._names if (p := self.store.project(n)) and p.repo is None)
        self._names.insert(repos, name)
        self._give_colours()  # a colour of its own; no one else's changes
        self.store.log(name, "repo_added", {"path": str(path)}, self.clock())
        return name

    async def finish_task(self, name: str) -> None:
        """Remove a finished task: its session, worktree and branch. Only once
        everything is committed and the branch is merged, so nothing is lost."""
        task, repo, branch = self._task(name)
        if self.is_working(name) or task.state is RunState.WORKING:
            raise HubError(f"{name} is working. Finish it when its card comes.")
        if not await git.is_clean(task.path):
            raise HubError(f"{name} has changes that are not committed.")
        targets = await _main_branches(repo.path)
        merged = await git.merged_into(repo.path, branch, targets)
        if merged is None:
            # Merged on GitHub, perhaps, and not yet pulled; or squashed.
            merged = await push.merged_upstream(task.path, repo.path)
        if merged is None:
            raise HubError(f"{branch} is not merged into {targets[0]} yet.")
        await self._remove_task(task, repo, branch, "task_finished", {"merged": merged})

    async def merge_and_close(self, card_id: int) -> bool:
        """A task card's "Merge and close". A task whose branch is merged
        already, with nothing left uncommitted, finishes at once, as closing
        its card used to finish it. Otherwise its session is told to merge,
        as the reply "merge and close" tells it, and the task finishes once
        Usher has checked the merge. Returns whether it finished at once."""
        card = self.store.card(card_id)
        if card is None:
            raise HubError("There is no such card.")
        transition(card.kind, card.state, Action.REPLY)  # an open reply card
        task, repo, branch = self._task(card.project)
        free = not self.is_working(task.name) and task.state is not RunState.WORKING
        if free and task.progress is None and await git.is_clean(task.path):
            merged = await git.merged_into(repo.path, branch, await _main_branches(repo.path))
            if merged is not None:
                payload = {"merged": merged, "by": "merge and close"}
                await self._remove_task(task, repo, branch, "task_finished", payload)
                return True
        self.act(card_id, Action.REPLY, "merge and close", by="button")
        return False

    async def discard_task(self, name: str) -> str:
        """Throw a task's work away: its session ends, and its worktree, with
        any changes not committed, and its branch, with any commits not
        merged, are deleted. Not while it is working. Returns the commit the
        branch was at: git keeps it for a while, so the branch can be made
        again (`git branch <branch> <commit>`)."""
        task, repo, branch = self._task(name)
        if self.is_working(name) or task.state is RunState.WORKING or task.progress is not None:
            raise HubError(f"{name} is working. Discard it once its card comes.")
        ok, tip = await git.run(repo.path, "rev-parse", "--verify", f"refs/heads/{branch}")
        tip = tip.strip() if ok else ""
        await self._remove_task(task, repo, branch, "task_discarded", {"at": tip}, force=True)
        return tip

    def _task(self, name: str) -> tuple[ProjectRow, ProjectRow, str]:
        """A task Usher started, the repo it is of, and its branch."""
        task = self.project(name)
        if task.repo is None or task.branch is None or not task.worktree:
            raise HubError(f"{name} is not a task Usher started.")
        return task, self.project(task.repo), task.branch

    async def _remove_task(
        self,
        task: ProjectRow,
        repo: ProjectRow,
        branch: str,
        event: str,
        payload: dict[str, Any],
        *,
        force: bool = False,
    ) -> None:
        """Its session, worktree and branch go, its open cards close, and it is
        marked finished. Only once its branch is known to be merged, or, with
        `force`, when its work is being discarded: then the worktree goes even
        with changes in it."""
        name = task.name
        self._disarm(name)
        # End its session, also one running on from before a restart and not
        # yet taken up, before its worktree goes.
        session = self._sessions.get(name) or self._session(name)
        self._sessions.pop(name, None)
        await session.close()
        forced = ("--force", "--force") if force else ()  # twice: also a locked one
        ok, out = await git.run(repo.path, "worktree", "remove", *forced, str(task.path))
        if not ok:
            if task.path.resolve() in [p.resolve() for p in await git.worktrees(repo.path)]:
                raise HubError(f"Could not remove the worktree: {out.strip()}")
            # Git let the worktree go but could not delete its folder: something,
            # such as Finder's .DS_Store, was written into it as git emptied it.
            await asyncio.to_thread(shutil.rmtree, task.path, ignore_errors=True)
            if task.path.exists():
                log.warning("%s: finished, but could not delete %s", name, task.path)
        # Merged, as checked above, or discarded. -D, since git does not see
        # a squash merge.
        await git.run(repo.path, "branch", "-D", branch)
        await git.drop_snapshot(repo.path, name)
        now = self.clock()
        for card in self.store.open_cards(name):
            self._finish(card, CardState.CLOSED, None, now)
        self.store.set_queued([q.id for q in self.store.queued(name)], "dropped", now)
        self._drop_grant(name)
        self.store.finish_task(name, now)
        self.store.log(name, event, {"branch": branch, **payload}, now)
        self._names.remove(name)

    def snooze(self, card_id: int, minutes: float, by: str = "you", why: str = "") -> None:
        """Set an open card aside with "not now": out of the queue for
        `minutes`, then back in its place."""
        card = self.store.card(card_id)
        if card is None or card.state is not CardState.OPEN:
            raise HubError("That card is not waiting any more.")
        if minutes <= 0:
            raise HubError("Set a card aside for a while: a number of minutes above 0.")
        now = self.clock()
        self.store.snooze_card(card_id, now + minutes * 60)
        payload = {"card": card_id, "minutes": minutes, "by": by, "why": why}
        self.store.log(card.project, "card_snoozed", payload, now)

    def bring_back(self, card_id: int, by: str = "you") -> None:
        """Put a card set aside with "not now", or skipped, back in its place
        in the queue now, as if it had been neither. A card already in its
        place stays there."""
        card = self.store.card(card_id)
        if card is None or card.state is not CardState.OPEN:
            raise HubError("That card is not waiting any more.")
        now = self.clock()
        if card.snoozed_until is not None and card.snoozed_until > now:
            self.store.snooze_card(card_id, None)
            self.store.log(card.project, "card_unsnoozed", {"card": card_id, "by": by}, now)
        elif card.skipped_at is not None:
            self.store.skip_card(card_id, None)
            self.store.log(card.project, "card_unskipped", {"card": card_id, "by": by}, now)
        elif (focus := self.focus()) is not None and not self.in_focus(card.project):
            raise HubError(
                f"Card {card_id} is held until the focus on {focus.project} ends, at "
                f"{when(focus.until, now)}. End the focus to have it back now."
            )

    def set_focus(
        self, project: str, minutes: float | None = None, by: str = "you", why: str = ""
    ) -> FocusState:
        """Start a focus block on the project's repo, its tasks included, for
        `minutes` (BLOCK unless given): until it ends, only its cards are in
        the queue, and the overview folds the other projects away. On the repo
        in focus already, the same block goes on until `minutes` from now."""
        repo = self.repo_of(self.project(project).name)
        minutes = BLOCK if minutes is None else minutes
        if not 0 < minutes <= BLOCK_MOST:
            raise HubError(
                f"A focus lasts up to {BLOCK_MOST / 60:g} hours. For longer, raise the "
                "project's weight instead: its cards then come first, and nothing is held."
            )
        now = self.clock()
        running = self.focus()
        same = running is not None and running.project == repo
        if running is not None and not same:
            self.clear_focus(by, f"for {repo}")
        since = running.since if running is not None and same else now
        value = {"project": repo, "since": since, "until": now + minutes * 60, "by": by, "why": why}
        self.store.set_setting("focus", value)
        self.store.log(repo, "focus_extended" if same else "focus_set", value, now)
        return FocusState(repo, since, now + minutes * 60, by, why)

    def extend_focus(self, minutes: float) -> None:
        """Give the focus block `minutes` more: the one that runs, or the last
        one, taken up again now that it has ended."""
        f = self._last_block()
        if f is None:
            raise HubError("There is no focus to go on with.")
        now = self.clock()
        value = {**f, "until": max(float(f["until"]), now) + minutes * 60, "seen": False}
        self.store.set_setting("focus", value)
        self.store.log(str(f["project"]), "focus_extended", {**value, "by": "you"}, now)

    def clear_focus(self, by: str = "you", why: str = "") -> None:
        """End the focus block now: every card is in the queue again. The
        setting stays, ended, for `block_over`."""
        current = self.focus()
        f = self._last_block()
        if current is None or f is None:
            return
        now = self.clock()
        self.store.set_setting("focus", {**f, "until": now})
        self.store.log(current.project, "focus_cleared", {"by": by, "why": why}, now)

    def see_block(self) -> None:
        """Put the block that ended away: you have seen what came in."""
        f = self._last_block()
        if f is not None and f["until"] <= self.clock():
            self.store.set_setting("focus", {**f, "seen": True})

    def peeked(self) -> None:
        """You opened the rows a focus block folds away: noted, since how
        often says whether the block holds (FOCUS-PLAN.md, section 7)."""
        focus = self.focus()
        if focus is not None:
            self.store.log(focus.project, "focus_peeked", {}, self.clock())

    def used_offer(self, project: str, kind: str) -> None:
        """During a focus block, you used what a session's page offers while
        it works: "queue", "task" or "changes"."""
        if self.in_focus(project):
            self.store.log(project, "offer_used", {"kind": kind}, self.clock())

    def set_weight(self, project: str, weight: int, by: str = "you", why: str = "") -> None:
        self.project(project)
        now = self.clock()
        self.store.set_weight(project, weight)
        self.store.log(project, "weight_changed", {"weight": weight, "by": by, "why": why}, now)

    # "Usher may send"

    def grants(self) -> dict[str, Grant]:
        """The grants of "usher may send" in force, by the project each is
        on: those in usher.toml, and those made since, whose time is not up."""
        now = self.clock()
        found: dict[str, Grant] = {}
        for name in self._may_send & set(self._names):
            found[name] = Grant(name, None, lasting=True)
        for name, g in self._granted().items():
            p = self.store.project(name)
            until = g.get("until")
            until = float(until) if isinstance(until, int | float) else None
            if p is None or name not in self._names or (until is not None and until <= now):
                continue
            found[name] = Grant(name, until, task=p.repo is not None)
        return found

    def may_send(self, project: str) -> Grant | None:
        """Whether the usher agent may send to the project with no click: the
        grant on it, or on the repo it is a task of."""
        p = self.project(project)
        grants = self.grants()
        return grants.get(p.name) or (grants.get(p.repo) if p.repo else None)

    def grant_send(
        self, project: str, minutes: float | None = None, by: str = "you", why: str = ""
    ) -> Grant:
        """Mark a project "usher may send": the usher agent may send to its
        session with no click (its `send_instruction`), and, on a repo, to
        its tasks'. For `minutes`, or with none, a task's until it ends, and
        a repo's until taken back, kept in usher.toml as `usher_may_send =
        true` (in the hub's database, with no usher.toml). A grant takes the
        place of the one before it on the same project."""
        p = self.project(project)
        if minutes is not None and minutes <= 0:
            raise HubError("Grant it for a while: a number of minutes above 0.")
        now = self.clock()
        until = now + minutes * 60 if minutes else None
        lasting = until is None and p.repo is None and self.config is not None
        if lasting != (p.name in self._may_send):
            self._set_lasting(p.name, lasting)
        granted = self._granted()
        granted.pop(p.name, None)
        if not lasting:
            granted[p.name] = {"since": now, "until": until}
        self.store.set_setting(MAY_SEND, granted or None)
        payload = {"until": until, "lasting": lasting, "by": by, "why": why}
        self.store.log(p.name, "send_granted", payload, now)
        return Grant(p.name, until, lasting=lasting, task=p.repo is not None)

    def revoke_send(self, project: str, by: str = "you") -> None:
        """Take "usher may send" back from a project: the usher agent only
        proposes what it would send to it again. A task covered by its repo's
        grant is not taken out of it alone."""
        p = self.project(project)
        had = p.name in self._may_send or p.name in self.grants()
        if p.name in self._may_send:
            self._set_lasting(p.name, False)
        self._drop_grant(p.name)
        if not had:
            through = self.may_send(p.name)
            if through is not None:
                raise HubError(
                    f'{p.name} is covered by "usher may send" on its repo, {through.project}: '
                    "take that back instead."
                )
            raise HubError(f'{p.name} is not marked "usher may send".')
        self.store.log(p.name, "send_revoked", {"by": by}, self.clock())

    def _granted(self) -> dict[str, dict[str, Any]]:
        found = self.store.setting(MAY_SEND)
        return dict(cast("dict[str, dict[str, Any]]", found)) if isinstance(found, dict) else {}

    def _drop_grant(self, name: str) -> None:
        granted = self._granted()
        if granted.pop(name, None) is not None:
            self.store.set_setting(MAY_SEND, granted or None)

    def _set_lasting(self, name: str, allowed: bool) -> None:
        """Set or take out a repo's `usher_may_send` in usher.toml."""
        if self.config is not None:
            try:
                config.set_usher_may_send(self.config, name, allowed)
            except config.ConfigError as e:
                raise HubError(f"Could not change usher.toml: {e}") from None
        if allowed:
            self._may_send.add(name)
        else:
            self._may_send.discard(name)

    # Sending

    def _check_free(self, project: str) -> None:
        if self.stopping:
            raise HubError("The hub is shutting down.")
        if self.is_working(project):
            raise HubError(f"{project} is still working; its card will come when the turn ends.")

    def _closes(self, project: str, text: str) -> bool:
        """Whether `text` is "merge and close", which only a task Usher started
        takes, and not while its background work runs, as removing the
        task would stop it."""
        if not is_merge_and_close(text):
            return False
        p = self.project(project)
        if p.repo is None or p.branch is None or not p.worktree:
            raise HubError(
                f'"Merge and close" is for tasks Usher started, and {project} is not one. '
                "Nothing was sent."
            )
        if p.progress is not None:
            raise HubError(
                f'{project}\'s background work is still running. "Merge and close" once it ends.'
            )
        if self.store.queued(project):
            raise HubError(
                f'Messages are held for {project}. Send them or take them back before "merge '
                'and close".'
            )
        self.project(p.repo)  # still one of Usher's, to merge into
        return True

    def _deliver(
        self,
        project: str,
        text: str,
        images: Sequence[Image] = (),
        closes: bool = False,
        prompt: str | None = None,
        yours: bool = True,
    ) -> None:
        """Send `text`, as `prompt` if given, which only the session sees
        (with the usher agent's heading on what it sent). With `closes`, it
        is "merge and close": the session is told how to merge, and the task
        closes once Usher has checked it. Unless it is all the usher agent's
        (not `yours`), the checkout is kept as it stands first, for the
        changes since your last message."""
        self._disarm(project)
        now = self.clock()
        p = self.store.project(project)
        if p is not None and p.progress is not None:
            # A message to a paused project, such as a question: its answer
            # gets a card even though background work is still running.
            self._asked_while_paused.add(project)
            self._keep(ASKED_WHILE_PAUSED, self._asked_while_paused)
        self._working.add(project)
        self._awaited_at_start.discard(project)  # this message is no one's to lose
        self._idle.clear()
        said = _said(text, images)
        self.store.set_last_instruction(project, said)
        self.store.set_state(project, RunState.WORKING)
        self.store.touch(project, now)
        self.store.log(project, "instruction_sent", {"text": said, "images": len(images)}, now)
        prompt = text if prompt is None else prompt
        if closes and p is not None and p.repo is not None:
            repo = self.project(p.repo)
            prompt = MERGE_AND_CLOSE_PROMPT.format(
                branch=p.branch, main=repo.path, mark=MERGED_MARK
            )
            self._closing.add(project)
            self._keep(CLOSING, self._closing)
        task = asyncio.create_task(
            self._send(project, prompt, images, keep=yours), name=f"send:{project}"
        )
        self._deliveries.add(task)
        task.add_done_callback(self._deliveries.discard)
        if not closes:  # the work it names is done; the title stays
            self._retitle(project)

    def _retitle(self, project: str) -> None:
        """Ask for a title from the messages sent so far: the first names the
        work, and later ones can change it."""
        task = asyncio.create_task(self._title(project), name=f"title:{project}")
        self._titling.add(task)
        task.add_done_callback(self._titling.discard)

    async def _title(self, project: str) -> None:
        p = self.store.project(project)
        prompts = self.store.instructions(project, TITLE_PROMPTS)
        if p is None or not prompts:
            return
        try:
            title = await self.agent.title(prompts, p.title, p.model)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("%s: could not write a title", project)
            return
        if self.store.instructions(project, TITLE_PROMPTS) != prompts:
            return  # cleared meanwhile, or a newer message's title is on its way
        if title and title != p.title:
            self.store.set_title(project, title)
            self.store.log(project, "titled", {"title": title}, self.clock())

    async def _send(
        self, project: str, text: str, images: Sequence[Image] = (), keep: bool = False
    ) -> None:
        session = self._session(project)
        if keep:
            await self._keep_snapshot(project)
        try:
            await session.send(text, images)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("could not send to %s", project)
            await session.close()  # dropped below; it must not run on unseen
            await self._session_ended(project, e)

    async def _keep_snapshot(self, project: str) -> None:
        """Keep the project's checkout as it stands before the session gets
        your message (`git.keep_snapshot`). The message goes either way: a
        failure costs only the changes since it."""
        path = self.project(project).path
        if not any((folder / ".git").exists() for folder in (path, *path.parents)):
            return
        try:
            if not await git.keep_snapshot(path, project):
                # Not an older message's, which would pass for this one's.
                await git.drop_snapshot(path, project)
                log.warning("%s: could not keep its files as they were at your message", project)
        except OSError:
            log.exception("%s: could not keep its files as they were at your message", project)

    def _session(self, project: str) -> Session:
        session = self._sessions.get(project)
        if session is None:
            p = self.project(project)
            spec = SessionSpec(cwd=p.path, model=p.model, resume=p.session_id)
            session = self.agent.session(spec, _Listener(self, project))
            self._sessions[project] = session
        return session

    def _done_working(self, project: str) -> None:
        self._working.discard(project)
        if not self._working:
            self._idle.set()

    # What sessions report

    def _session_started(self, project: str, session_id: str) -> None:
        p = self.store.project(project)
        if p is not None and p.session_id != session_id:
            self.store.set_session_id(project, session_id)
            self.store.log(project, "session_id", {"session_id": session_id}, self.clock())

    def _activity(self, project: str, doing: str = "") -> None:
        if doing:
            self._doing[project] = doing
        self.store.touch(project, self.clock())
        p = self.store.project(project)
        # A turn the session started by itself, such as for a finished
        # background task, shows as working too.
        if p is not None and p.state is not RunState.WORKING:
            self.store.set_state(project, RunState.WORKING)

    def _turn_ended(self, project: str, result: TurnResult) -> None:
        if self.stopping and result.is_error:
            # Ctrl-C on the hub's terminal reaches the sessions' CLIs too, and
            # each cuts its turn short with an error. Leave the project
            # working, so the next start reports it as interrupted.
            return
        now = self.clock()
        self._doing.pop(project, None)
        if result.session_id:
            self._session_started(project, result.session_id)
        # A background agent's permission request can still be waiting when a
        # turn ends; only requests nobody waits on any more go stale.
        self._expire_permissions(project, now, keep_live=True)
        payload = {
            "answered": result.answered,
            "is_error": result.is_error,
            "running": list(result.running),
            "stopped": result.stopped,
        }
        self.store.log(project, "turn_ended", payload, now)
        if result.stopped:
            self._turn_stopped(project, result, now)
            return
        # Asked to stop, but it ended before the stop reached it: what is held
        # for it waits all the same.
        stop_asked = self._stops.pop(project, None) is not None
        # The likely answers it offers go on its card, as buttons, and out of
        # its text everywhere else; "merge and close" has a button already.
        said, offered = split_replies(result.text)
        text = said.strip()
        replies = tuple(r for r in offered if not is_merge_and_close(r))
        p = self.store.project(project)
        paused = p is not None and p.progress is not None
        asked = result.answered and project in self._asked_while_paused
        if asked:
            self._asked_while_paused.discard(project)
            self._keep(ASKED_WHILE_PAUSED, self._asked_while_paused)
        # The end of the work a "merge and close" started, not a pause in it.
        ended = result.answered or not self.is_working(project)
        paused_on = bool(result.running) and (asked or not result.is_error)
        checking = project in self._closing and ended and not paused_on
        if result.running and not result.is_error and not asked:
            # Background work it started (subagents, shells, monitors) is
            # still running, and each one's end brings a turn of its own.
            # This is progress, not the end of the work: say where it is on
            # the overview instead of a card. An empty progress still marks
            # the project paused.
            self.store.set_progress(project, text or (p.progress if p else None) or "")
            self.store.set_state(project, RunState.WORKING)
        elif asked and result.running:
            # The answer to a message sent while paused; the work goes on.
            self._add_reply(project, text or EMPTY_REPLY, now, replies)
            self.store.set_progress(project, "")
            self.store.set_state(project, RunState.WORKING)
        elif checking:
            # The end of "merge and close": the card waits for the merge to be
            # checked, and comes only if the task is kept.
            self.store.set_state(project, RunState.ERROR if result.is_error else RunState.IDLE)
        else:
            # A paused project gets its card when the work ends, said or not.
            if result.answered or text or paused:
                self._add_reply(project, text or EMPTY_REPLY, now, replies)
            if result.answered or not self.is_working(project):
                self.store.set_state(project, RunState.ERROR if result.is_error else RunState.IDLE)
        if result.answered:
            self._done_working(project)
            self._awaited_at_start.discard(project)
        if checking:
            self._close_if_merged(project, text, result.is_error)
        self.store.touch(project, now)
        if result.answered and not result.is_error and not checking and not stop_asked:
            self._flush_held(project)
        self._arm_idle_compaction(project)  # if it is left at rest
        self._refresh_if_stale(project)  # likewise

    def _turn_stopped(self, project: str, result: TurnResult, now: float) -> None:
        """A turn `stop` cut short ended: a card says so, with what the agent
        had said, and the session waits for your word. Nothing held for it
        goes: you stopped it to change course. A message of yours it had not
        taken up yet (sent to it while it ran a turn of its own) is still to
        be answered, so the project works on for it."""
        by = self._stops.pop(project, None)
        p = self.store.project(project)
        text = split_replies(result.text)[0].strip()
        said = text or (p.progress if p is not None and p.progress else "")
        ended = result.answered or not self.is_working(project)
        closing = self._forget_message(project) if ended else False
        held = len(self.store.queued(project))
        self._add_reply(project, stopped_body(said, by, closing, held), now)
        if ended:
            self.store.set_state(project, RunState.IDLE)
            self._done_working(project)
        self.store.touch(project, now)
        self._arm_idle_compaction(project)
        self._refresh_if_stale(project)

    async def _session_ended(self, project: str, error: BaseException) -> None:
        self._sessions.pop(project, None)
        self._doing.pop(project, None)
        self._stops.pop(project, None)
        self._disarm(project)
        self._compacting.discard(project)
        if self.stopping:
            return
        now = self.clock()
        self._expire_permissions(project, now)
        self.store.log(project, "session_ended", {"error": repr(error)}, now)
        p = self.store.project(project)
        closing = self._forget_message(project)
        if self.is_working(project) or (p is not None and p.state is RunState.WORKING):
            body = f"**The session stopped before it finished.**\n\n```\n{error}\n```\n\n"
            body += f"{CLOSE_CUT_OFF} " if closing else ""
            self._add_reply(project, body + "Reply to resume it.", now)
            self.store.set_state(project, RunState.ERROR)
            self._done_working(project)

    def _forget_message(self, project: str) -> bool:
        """The message in flight will get no answer: forget what it asked
        for. Returns whether it was "merge and close"."""
        self._awaited_at_start.discard(project)
        closing = project in self._closing
        if closing:
            self._closing.discard(project)
            self._keep(CLOSING, self._closing)
        if project in self._asked_while_paused:
            self._asked_while_paused.discard(project)
            self._keep(ASKED_WHILE_PAUSED, self._asked_while_paused)
        return closing

    def _nothing_under_way(self, project: str) -> None:
        """A session taken up after a restart has no turn under way and no
        answer waiting, while the hub waited, as it started, for one: the
        message was cut off on its way, so its answer never comes. Say so in
        a card, rather than leave the project working, with Send off, for
        good. Not for a message sent since the start, which the session may
        just not have had yet.

        A question to a paused project lost this way goes unnoticed: its
        background work keeps `claude` in a turn, so something is under way.
        The turn their end brings does not answer it, and the project stays
        working until the next restart finds it so."""
        if self.stopping or project not in self._awaited_at_start:
            return
        self._awaited_at_start.discard(project)
        now = self.clock()
        p = self.store.project(project)
        closing = self._forget_message(project)
        paused = p is not None and p.progress is not None
        said = p.last_instruction if p is not None else None
        self._add_reply(project, lost_body(said, closing), now)
        if paused:  # its background work is still running
            self.store.set_progress(project, "")
        else:
            self.store.set_state(project, RunState.IDLE)
        self.store.log(project, "message_lost", {}, now)
        self._done_working(project)
        self._refresh_if_stale(project)  # skipped at reattach, while it was awaited

    # Idle compaction

    def _arm_idle_compaction(self, project: str) -> None:
        """The session is left idle: if its conversation is long, set it to
        be compacted before its prompt cache expires (`_compact_if_idle`)."""
        self._disarm(project)
        if not self.idle_compaction or self.stopping:
            return
        task = asyncio.create_task(self._arm(project), name=f"arm:{project}")
        self._arming.add(task)
        task.add_done_callback(self._arming.discard)

    async def _arm(self, project: str) -> None:
        p = self.store.project(project)
        if p is None or not p.session_id or not self._at_rest(project):
            return
        call = await asyncio.to_thread(self._last_call, p.session_id)
        if call is None or not call.one_hour or call.context < IDLE_COMPACT_MIN_TOKENS:
            return
        if not self._at_rest(project):  # it moved on while its transcript was read
            return
        delay = max(0.0, call.at + IDLE_COMPACT_AFTER - self.clock())
        self._disarm(project)
        loop = asyncio.get_running_loop()
        self._idle_timers[project] = loop.call_later(delay, self._fire, project, call.at)

    def _fire(self, project: str, at: float) -> None:
        self._idle_timers.pop(project, None)
        task = asyncio.create_task(self._compact_if_idle(project, at), name=f"compact:{project}")
        self._arming.add(task)
        task.add_done_callback(self._arming.discard)

    def _disarm(self, project: str) -> None:
        timer = self._idle_timers.pop(project, None)
        if timer is not None:
            timer.cancel()

    def _at_rest(self, project: str) -> bool:
        """Whether nothing is under way that compacting the session, or
        starting its `claude` again, would get in the way of: no turn of
        yours or the session's own, no background work, no permission asked,
        no message on its way or held, and a session running here to ask."""
        p = self.store.project(project)
        if p is None or project not in self._names or self.stopping:
            return False
        if self.is_working(project) or p.state is RunState.WORKING or p.progress is not None:
            return False
        if any(c.kind is Kind.PERMISSION for c in self.store.open_cards(project)):
            return False
        if self.store.queued(project):
            return False
        session = self._sessions.get(project)
        return session is not None and not session.sending()

    async def _compact_if_idle(self, project: str, at: float) -> None:
        """Compact the session, if it is still idle, its latest call is still
        the one the timer was set for (nothing happened since, here or in a
        terminal) and its cache is still warm. A message sent meanwhile is
        held, and goes when the compaction ends (`_compacted`)."""
        p = self.store.project(project)
        if p is None or not p.session_id or not self._at_rest(project):
            return
        call = await asyncio.to_thread(self._last_call, p.session_id)
        now = self.clock()
        if call is None or call.at != at or call.context < IDLE_COMPACT_MIN_TOKENS:
            return
        if now - at > CACHE_LIFE - CACHE_MARGIN or not self._at_rest(project):
            return
        session = self._sessions[project]
        self._compacting.add(project)
        self._doing[project] = COMPACTING
        self.store.log(project, "idle_compaction", {"context": call.context}, now)
        try:
            asked = await session.compact()
        except Exception:
            log.exception("%s: could not ask the session to compact", project)
            asked = False
        if not asked:  # not running here any more, or taken over in a terminal
            self._compacting.discard(project)
            self._doing.pop(project, None)
            self._flush_held(project)

    def _compacted(self, project: str, before: int | None, after: int | None, failed: bool) -> None:
        """The compaction is done: what was held for the session meanwhile
        goes to it now."""
        self._compacting.discard(project)
        self._doing.pop(project, None)
        payload = {"before": before, "after": after, "failed": failed}
        self.store.log(project, "session_compacted", payload, self.clock())
        if failed:
            log.warning("%s: idle compaction failed", project)
        self._flush_held(project)
        self._refresh_if_stale(project)  # not at rest while it compacted

    # What a session's `claude` was started with

    def _refresh_if_stale(self, project: str) -> None:
        """The session is left at rest: if its `claude` was started with
        another prompt than this hub's, another model than its project's
        now, or another Claude Code than this hub chose (cli.py), as one a
        relay kept through an update or a change to usher.toml was, have it
        started again, resuming its conversation (`Session.refresh`, which
        checks all three, agent.Spawned). The CLI goes
        on sending the prompt it recorded for the conversation until a
        compaction records the new `claude`'s (docs/sdk-notes.md, Step 2
        note 22). A message sent meanwhile waits for the new `claude`."""
        if self.stopping or not self._at_rest(project):
            return
        session = self._sessions[project]
        task = asyncio.create_task(self._refresh(project, session), name=f"refresh:{project}")
        self._refreshing.add(task)
        task.add_done_callback(self._refreshing.discard)

    async def _refresh(self, project: str, session: Session, asked: bool = False) -> str | None:
        def at_rest() -> bool:
            return self._sessions.get(project) is session and self._at_rest(project)

        try:
            p = self.store.project(project)
            if p is None:
                return None
            why = await session.refresh(at_rest, p.model, asked)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("%s: could not start its claude again", project)
            if asked:
                raise HubError(
                    f"{project} could not be restarted; the hub's log says why."
                ) from None
            return None
        if why is not None:
            log.info("%s: starting its claude again, resuming (%s)", project, why)
            payload = {"why": why, **({"by": "you"} if asked else {})}
            self.store.log(project, "session_restarted", payload, self.clock())
        return why

    async def restart(self, project: str) -> str:
        """ "restart" on the overview's row, once the user said yes: start the
        session's `claude` again, resuming its conversation, as an update
        does for an old prompt, model or Claude Code (`_refresh_if_stale`), and with the
        same care: only while nothing is under way in it. Says what it did."""
        p = self.project(project)
        session = self._sessions.get(project)
        if session is None:
            raise HubError(
                f"{project} has no claude running, so there is nothing to restart: its next "
                "message starts one, with Usher's current prompt and its model."
            )
        if not self._at_rest(project):
            raise HubError(
                f"{project} is not idle (a turn, background work, a permission card or a "
                "message under way), so it was not restarted. Try again once it is."
            )
        why = await self._refresh(project, session, asked=True)
        if why is None:
            raise HubError(
                f"{project} was not restarted: something under way in it would be cut short "
                "(background work, a message on its way). Try again once it is idle."
            )
        return f"Restarting {project}: its conversation goes on in a new claude, on {p.model}."

    async def _ask_permission(self, project: str, ask: PermissionAsk) -> Permission:
        """A card for the session's question, unless a rule kept for its repo
        allows it: then it is allowed at once, and the event says which."""
        p = self.store.project(project)
        found = self._allowed_by(p, ask.tool_name, ask.tool_input) if p is not None else []
        if found:
            self._log_allowed(project, ask.tool_name, ask.tool_input, found, None)
            return Permission.ALLOW_REPO
        body = json.dumps(
            {
                "tool_name": ask.tool_name,
                "tool_input": ask.tool_input,
                "rules": list(ask.rules),
                "title": ask.title,
            }
        )
        now = self.clock()
        card_id = self.store.add_card(project, Kind.PERMISSION, body, now)
        self.store.log(project, "card_created", {"card": card_id, "kind": "permission"}, now)
        future: asyncio.Future[Permission] = asyncio.get_running_loop().create_future()
        self._waiting[card_id] = future
        try:
            return await future
        except asyncio.CancelledError:
            # The CLI withdrew the request, or the session is going away. At
            # shutdown the card stays open so the next start can report it.
            card = self.store.card(card_id)
            if not self.stopping and card is not None and card.state is CardState.OPEN:
                self._finish(card, CardState.STALE, None, self.clock())
            raise
        finally:
            self._waiting.pop(card_id, None)

    def _expire_permissions(self, project: str, at: float, *, keep_live: bool = False) -> None:
        """Mark the project's open permission cards stale. With `keep_live`,
        a request the session is still waiting on is left open: cancelling it
        would leave the CLI waiting for an answer that never comes."""
        for card in self.store.open_cards(project):
            if card.kind is not Kind.PERMISSION:
                continue
            future = self._waiting.get(card.id)
            live = future is not None and not future.done()
            if keep_live and live:
                continue
            self._finish(card, CardState.STALE, None, at)
            if future is not None and live:
                future.cancel()

    # Permission rules kept for a repo (rules.py)

    def rules_for(self, project: str) -> list[RuleRow]:
        """The rules kept for the project's repo, which a task shares."""
        return self.store.rules(self.repo_of(project))

    def repo_of(self, project: str) -> str:
        """The repo a project belongs to: a task's repo, or the project itself."""
        p = self.store.project(project)
        return (p.repo or p.name) if p is not None else project

    def suggested_rules(self, card: CardRow) -> list[str]:
        """What "Always allow in this repo" offers for a permission card, to
        edit before it is kept (rules.suggest)."""
        p = self.store.project(card.project)
        if p is None or card.kind is not Kind.PERMISSION:
            return []
        tool, tool_input, offered = _asked(card)
        return [str(r) for r in rules.suggest(tool, tool_input, offered, p.path)]

    def allow_in_repo(self, card_id: int, text: str) -> Allowed:
        """ "Always allow in this repo": keep the rules in `text`, one per
        line, for the card's repo, so its sessions and its tasks' are not
        asked again for what they cover, and allow the card's request. Other
        questions waiting in the repo that they cover are allowed too."""
        card = self.store.card(card_id)
        if card is None:
            raise HubError("There is no such card.")
        transition(card.kind, card.state, Action.ALLOW_REPO)
        try:
            kept = rules.parse_lines(text)
        except rules.RuleError as e:
            raise HubError(str(e)) from None
        if not kept:
            raise HubError("Write the rule to keep first.")
        now = self.clock()
        future = self._waiting.get(card.id)
        if future is None or future.done():
            self._finish(card, CardState.STALE, None, now)
            raise HubError("The session is no longer waiting for this permission.")
        p = self.project(card.project)
        repo = p.repo or p.name
        have = {r.rule for r in self.store.rules(repo)}
        for rule in map(str, kept):
            if rule not in have:
                self.store.add_rule(repo, rule, now, card.id)
                self.store.log(card.project, "rule_added", {"repo": repo, "rule": rule}, now)
        tool, tool_input, _ = _asked(card)
        covers = bool(rules.allowed_by(kept, tool, tool_input, p.path))
        self._finish(card, CardState.ANSWERED, Permission.ALLOW_REPO.value, now)
        future.set_result(Permission.ALLOW_REPO)
        others = self._allow_waiting(repo)
        return Allowed(repo, tuple(map(str, kept)), covers, others)

    def remove_rule(self, rule_id: int) -> RuleRow:
        """Stop keeping a rule: its repo's sessions are asked again."""
        row = self.store.rule(rule_id)
        if row is None:
            raise HubError("That rule is not kept any more.")
        now = self.clock()
        self.store.remove_rule(rule_id, now)
        self.store.log(row.repo, "rule_removed", {"repo": row.repo, "rule": row.rule}, now)
        return row

    def _allowed_by(
        self, project: ProjectRow, tool: str, tool_input: dict[str, Any]
    ) -> list[rules.Rule]:
        kept = rules.read([r.rule for r in self.store.rules(project.repo or project.name)])
        return rules.allowed_by(kept, tool, tool_input, project.path) if kept else []

    def _allow_waiting(self, repo: str) -> int:
        """Allow the questions waiting in `repo` that its rules now cover, as
        a background agent's may be. Returns how many."""
        allowed = 0
        for card_id, future in list(self._waiting.items()):
            card = self.store.card(card_id)
            p = self.store.project(card.project) if card is not None else None
            if card is None or p is None or future.done() or (p.repo or p.name) != repo:
                continue
            tool, tool_input, _ = _asked(card)
            found = self._allowed_by(p, tool, tool_input)
            if found and card.state is CardState.OPEN:
                self._log_allowed(card.project, tool, tool_input, found, card.id)
                self._finish(card, CardState.ANSWERED, Permission.ALLOW_REPO.value, self.clock())
                future.set_result(Permission.ALLOW_REPO)
                allowed += 1
        return allowed

    def _log_allowed(
        self,
        project: str,
        tool: str,
        tool_input: dict[str, Any],
        found: Sequence[rules.Rule],
        card: int | None,
    ) -> None:
        """A question a repo's rule answered: one card fewer for you."""
        payload: dict[str, Any] = {
            "repo": self.repo_of(project),
            "tool": tool,
            "asked": rules.subject(tool, tool_input)[:ASKED_LIMIT] or doing_line(tool, tool_input),
            "rules": [str(r) for r in found],
        }
        if card is not None:  # a card raised before the rule was kept
            payload["card"] = card
        self.store.log(project, "permission_allowed_by_rule", payload, self.clock())

    # Card bookkeeping

    def _add_reply(self, project: str, body: str, at: float, replies: Sequence[str] = ()) -> int:
        """Add a reply card. A project has at most one open reply card: a newer
        message folds the open one into itself, so nothing unread is lost, and
        the card keeps the open one's place in the queue. The replies it
        offers are the newer message's: it is the one to be answered."""
        created = at
        for card in self.store.open_cards(project):
            if card.kind is Kind.REPLY:
                body = card.body + MERGE_RULE + body
                created = min(created, card.created_at)
                self.store.finish_card(card.id, CardState.CLOSED, None, at)
                self.store.log(project, "card_merged", {"card": card.id}, at)
        card_id = self.store.add_card(project, Kind.REPLY, body, created, replies)
        self.store.set_progress(project, None)  # the card says where it is now
        self.store.log(project, "card_created", {"card": card_id, "kind": "reply"}, at)
        return card_id

    def _clear_if_done(self, project: str, at: float) -> bool:
        """Closing a project's last card ends its work, so its overview row goes
        blank, as for a project with nothing sent yet: no title, no "You said",
        no error. Not while anything else waits or it is still at work. Its
        session is kept, so the next message still has the conversation, and
        the next title is written from the messages sent after this. Returns
        whether it cleared it."""
        p = self.store.project(project)
        if p is None or p.state is RunState.WORKING or self.is_working(project):
            return False
        if self.store.open_cards(project):
            return False
        self.store.clear_work(project)
        self.store.log(project, "work_cleared", {"title": p.title}, at)
        return True

    def _finish_if_merged(self, name: str) -> None:
        """A task whose last card was closed is done with. With its work merged
        and nothing left uncommitted, its session, worktree and branch go, as
        "finish" did; otherwise they stay, so no work is lost."""

        async def finish() -> None:
            try:
                await self.finish_task(name)
            except HubError as e:
                log.info("%s: closed, but kept its worktree: %s", name, e)
                self.store.log(name, "task_kept", {"reason": str(e)}, self.clock())
            except Exception:
                log.exception("%s: could not finish the closed task", name)

        task = asyncio.create_task(finish(), name=f"finish:{name}")
        self._finishing.add(task)
        task.add_done_callback(self._finishing.discard)

    def _close_if_merged(self, project: str, reply: str, is_error: bool) -> None:
        """The end of the turn "merge and close" asked for. The task finishes
        only if git shows its branch merged into the main branch, nothing is
        left uncommitted, and the session ended its reply with MERGED_MARK,
        saying nothing failed; the session's word alone is not enough, nor is
        git's, which cannot see failing checks. Otherwise it is kept, and the
        reply comes as a card that says why. It counts as working until then,
        so nothing is sent to it meanwhile.

        Not while the hub is stopping: `shutdown` has stopped waiting for
        checks, so one started now would be cut off with the reply unsaved.
        The reply comes as a card at once, and the task is kept."""
        if self.stopping:
            body = merged_mark(reply)[0] or EMPTY_REPLY
            self._add_reply(project, body + MERGE_RULE + CHECK_CUT_OFF, self.clock())
            self._closing.discard(project)
            self._keep(CLOSING, self._closing)
            return
        self._working.add(project)
        self._idle.clear()

        async def close() -> None:
            try:
                await self._close_merged(project, reply, is_error)
            except Exception as e:
                log.exception("%s: could not check the merge", project)
                note = f"**Not closed.** The merge could not be checked: {e}"
                body = merged_mark(reply)[0] or EMPTY_REPLY
                self._add_reply(project, body + MERGE_RULE + note, self.clock())
            finally:
                self._closing.discard(project)
                self._keep(CLOSING, self._closing)

        def done(task: asyncio.Task[None]) -> None:
            # Out of `_finishing` before it stops working, so `drain` never
            # sees the project idle with this task, finished, still pending.
            self._finishing.discard(task)
            self._done_working(project)

        task = asyncio.create_task(close(), name=f"close:{project}")
        self._finishing.add(task)
        task.add_done_callback(done)

    async def _close_merged(self, project: str, reply: str, is_error: bool) -> None:
        said, confirmed = merged_mark(reply)
        body = said or EMPTY_REPLY
        merged: str | None = None
        try:
            task, repo, branch = self._task(project)
            if is_error:
                raise HubError("Its turn ended in an error.")
            if not await git.is_clean(task.path):
                raise HubError(f"{project} has changes that are not committed.")
            targets = await _main_branches(repo.path)
            merged = await git.merged_into(repo.path, branch, targets)
            if merged is None:
                raise HubError(f"{branch} is not merged into {targets[0]}.")
            if not confirmed:
                raise HubError(
                    f"{branch} is merged into {merged}, but the session did not say that "
                    "nothing failed."
                )
            payload = {"merged": merged, "by": "merge and close"}
            await self._remove_task(task, repo, branch, "task_finished", payload)
        except HubError as e:
            now = self.clock()
            note = f"**Not closed.** {e} The task, its worktree and its branch are kept."
            if merged is not None and not confirmed:
                note += ' If all is well, "Merge and close" on this card finishes the task.'
            self._add_reply(project, body + MERGE_RULE + note, now)
            self.store.log(project, "task_kept", {"reason": str(e), "by": "merge and close"}, now)
            return
        # Its reply, closed, among the old cards.
        now = self.clock()
        card_id = self.store.add_card(project, Kind.REPLY, body, now)
        self.store.log(project, "card_created", {"card": card_id, "kind": "reply"}, now)
        self.store.finish_card(card_id, CardState.CLOSED, None, now)
        self.store.log(project, "card_closed", {"card": card_id, "answer": None}, now)

    def _finish(
        self, card: CardRow, state: CardState, answer: str | None, at: float, by: str = ""
    ) -> None:
        self.store.finish_card(card.id, state, answer, at)
        payload: dict[str, object] = {"card": card.id, "answer": answer}
        if by:
            payload["by"] = by
        self.store.log(card.project, f"card_{state.value}", payload, at)


def _asked(card: CardRow) -> tuple[str, dict[str, Any], list[str]]:
    """What a permission card asks: the tool, its input, and the rules the
    session offered."""
    try:
        data = json.loads(card.body)
    except ValueError:
        data = None
    body: dict[str, Any] = cast("dict[str, Any]", data) if isinstance(data, dict) else {}
    tool_input = body.get("tool_input")
    offered = body.get("rules")
    return (
        str(body.get("tool_name", "")),
        cast("dict[str, Any]", tool_input) if isinstance(tool_input, dict) else {},
        [str(r) for r in cast("list[Any]", offered)] if isinstance(offered, list) else [],
    )


class _Listener:
    """What one project's session reports back to the hub."""

    def __init__(self, hub: Hub, project: str) -> None:
        self._hub = hub
        self._project = project

    async def session_started(self, session_id: str) -> None:
        self._hub._session_started(self._project, session_id)  # pyright: ignore[reportPrivateUsage]

    async def activity(self, doing: str = "") -> None:
        self._hub._activity(self._project, doing)  # pyright: ignore[reportPrivateUsage]

    async def ask_permission(self, ask: PermissionAsk) -> Permission:
        return await self._hub._ask_permission(self._project, ask)  # pyright: ignore[reportPrivateUsage]

    async def turn_ended(self, result: TurnResult) -> None:
        self._hub._turn_ended(self._project, result)  # pyright: ignore[reportPrivateUsage]

    async def session_ended(self, error: BaseException) -> None:
        await self._hub._session_ended(self._project, error)  # pyright: ignore[reportPrivateUsage]

    async def nothing_under_way(self) -> None:
        self._hub._nothing_under_way(self._project)  # pyright: ignore[reportPrivateUsage]

    async def compacted(self, before: int | None, after: int | None, failed: bool) -> None:
        self._hub._compacted(self._project, before, after, failed)  # pyright: ignore[reportPrivateUsage]


# Words that say nothing about the work, left out of a task's name.
_SLUG_SKIP = frozenset(
    {"a", "an", "and", "the", "to", "of", "in", "on", "for", "with", "please", "can"}
    | {"could", "you", "we", "i", "it", "is", "be", "this", "that", "then", "so", "let"}
    | {"lets", "now", "just"}
)


def _headed(text: str, heading: str) -> str:
    """A message as its session gets it: after its heading, if it has one."""
    return f"{heading}\n\n{text}" if heading and text else heading or text


def _said(text: str, images: Sequence[object]) -> str:
    """A message as text, with a note of its images, for the places that
    show or keep only text."""
    return " ".join(part for part in (text, images_note(len(images))) if part)


def is_merge_and_close(text: str) -> bool:
    """Whether a message is "merge and close" (or "merge & close"), the
    whole of it, in any case, perhaps with a full stop."""
    return MERGE_AND_CLOSE.fullmatch(text.strip().rstrip(".!").strip()) is not None


def merged_mark(reply: str) -> tuple[str, bool]:
    """A reply without MERGED_MARK, and whether it ended with it, on a line
    of its own, as a model may put it: in backticks, bold or a fenced block,
    perhaps with a full stop."""
    lines = reply.rstrip().splitlines()
    fenced = bool(lines) and _FENCE.fullmatch(lines[-1]) is not None
    if fenced:
        lines.pop()
    if not lines or lines[-1].strip().rstrip(".!").strip("`*_ ").lower() != MERGED_MARK:
        return reply.strip(), False
    lines.pop()
    if fenced and lines and _FENCE.fullmatch(lines[-1]):
        lines.pop()  # the block's opening fence
    return "\n".join(lines).strip(), True


_FENCE = re.compile(r"\s*(?:`{3,}|~{3,})\w*\s*")


def _folder(raw: str) -> Path:
    """The folder a repo being added is in, as the user typed it: a whole
    path, or one from ~."""
    if not raw:
        raise HubError("Give the repo's folder, such as ~/dev/webapp.")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise HubError(f"Give the folder's whole path, such as ~/dev/{raw}.")
    path = path.resolve()
    if not path.is_dir():
        raise HubError(f"{raw} is not a folder.")
    return path


async def _main_branches(repo: Path) -> list[str]:
    """The branches a task's work is merged into: the one checked out in the
    repo's main checkout, then main and master."""
    return [b for b in [await git.current_branch(repo), "main", "master"] if b]


def in_focus(p: ProjectRow, focus: FocusState) -> bool:
    """Whether the focus covers this project: it, or the repo it is a task of."""
    return focus.project in (p.name, p.repo)


# A model as `--model` takes it: an alias ("opus", "sonnet", "fable") or a
# model's full name ("claude-opus-5-5", "claude-opus-5-5[1m]").
MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\[\]-]{1,79}$")


def checked_model(model: str) -> str:
    """`model` as given, if it looks like one; else HubError."""
    model = model.strip()
    if not MODEL_NAME.match(model):
        raise HubError(
            f"{model!r} is not a model: give an alias of Claude Code's (opus, sonnet, fable) "
            "or a model's full name (claude-opus-5-5)."
        )
    return model


def task_slug(text: str) -> str:
    """A task's branch and folder name from its first instruction: its first
    few words that say something, such as "fix-login-bug"."""
    words = [w for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in _SLUG_SKIP]
    return "-".join(words[:4])[:40].strip("-") or "task"


def interrupted_body(
    waiting: list[CardRow], progress: str | None = None, closing: bool = False
) -> str:
    if progress is None:
        lines = ["**Usher restarted while this session was working**, so its turn was cut off."]
    else:
        lines = [
            "**Usher restarted while this session's background work was running**, "
            "so it was stopped."
        ]
        if progress:
            lines.append(f"It had said:\n\n{quote(progress)}")
    if waiting:
        lines.append("It was waiting for your permission to run:")
        for card in waiting:
            data = json.loads(card.body)
            lines.append(f"- {data.get('tool_name')}: `{_one_line(data.get('tool_input'))}`")
    if closing:
        lines.append(CLOSE_CUT_OFF)
    lines.append("Reply to resume the session where it stopped.")
    return "\n\n".join(lines)


STOPPED_BY = {"you": "You stopped", "usher": "The usher agent stopped"}


def stopped_body(said: str, by: str | None, closing: bool = False, held: int = 0) -> str:
    """The card for a turn `Hub.stop` cut short: who stopped it, what the
    agent had said, and what waits. It begins with STOPPED's words."""
    who = STOPPED_BY.get(by or "")
    lines = [f"**{who} this session.**" if who else "**This session was stopped.**"]
    if said:
        lines.append(f"Before the stop it had said:\n\n{quote(said)}")
    if closing:
        lines.append('"Merge and close" was stopped with it, so the task is kept.')
    if held == 1:
        lines.append(
            "1 message queued for it waits: it goes with your reply, unless you take it "
            "back on its row on the overview."
        )
    elif held:
        lines.append(
            f"{held} messages queued for it wait: they go with your reply, unless you "
            "take them back on its row on the overview."
        )
    lines.append("Reply to tell it what to do instead.")
    return "\n\n".join(lines)


def lost_body(said: str | None, closing: bool = False) -> str:
    """The card for a message the hub was stopped while handing to its
    session: no answer to it is coming. It begins with LOST, by which the
    card page knows it (web.py)."""
    lines = [LOST]
    if said:
        lines.append(f"Your message:\n\n{quote(said)}")
    if closing:
        lines.append(CLOSE_CUT_OFF)
    lines.append("To carry on, send it again as your reply.")
    return "\n\n".join(lines)


LOST = "**Usher restarted while sending your message, so the session never got it.**"


def quote(text: str) -> str:
    """`text` as a Markdown quote that keeps its lines."""
    return "  \n".join(f"> {line}" for line in text.splitlines())


def _one_line(tool_input: object) -> str:
    fields = cast(dict[str, Any], tool_input) if isinstance(tool_input, dict) else {}
    command = fields.get("command")
    text = command if isinstance(command, str) else json.dumps(tool_input)
    text = " ".join(text.split()).replace("`", "'")
    return text if len(text) <= 200 else text[:199] + "…"
