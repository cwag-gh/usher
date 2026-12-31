"""The two pages, their polled fragments and the actions behind their buttons."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import secrets
import tempfile
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Annotated, Any, cast
from urllib.parse import quote, unquote, urlencode, urlsplit

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import escape
from starlette.datastructures import UploadFile
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from usher import cli, git, memory, push, timers, tokens, views
from usher.agent import IMAGE_COUNT_LIMIT, IMAGE_LIMIT, IMAGE_TYPES, Image, images_note
from usher.cards import Action, CardError, CardState, Kind, RunState, Status, actions_for
from usher.db import CardRow, ProjectRow
from usher.hub import BLOCK, LOST, SNOOZES, Grant, Hub, HubError
from usher.update import NEW_LIMIT, Updates
from usher.usher_agent import (
    USHERS_OWN,
    WAITING,
    Brain,
    ChatImage,
    Tool,
    TurnListener,
    UsherAgent,
    link,
    sent_to,
    started_task,
)

log = logging.getLogger("usher.web")
HERE = Path(__file__).parent
LOCAL_HOSTS = ("127.0.0.1", "localhost")

# Actions a page may post. Supersede is the hub's own.
BUTTON_ACTIONS = {a for kind in Kind for a in actions_for(kind)}
RECENT_ALLOWED = 30  # the requests a repo's rules allowed, its rules page lists
# A session's statuses while it is at work (session_status), as its page shows
# them, with a spinner and its poll every second.
BUSY = ("working", "background", "stopping")
# The setting that keeps pull requests' drafts, and how many it keeps.
DRAFTS = "pr_drafts"
DRAFTS_KEPT = 20
# The hub's commit, on every response; and the page's, on every request htmx
# makes, so the bar knows a page is older than the hub (base.html).
COMMIT_HEADER = "X-Usher-Commit"
PAGE_HEADER = "X-Usher-Page"


KEY_FILE = "hub.key"  # in the relays' folder for the database (relay.home_for)
KEY_DAYS = 400  # the longest a browser keeps a cookie
NO_KEY = (
    "This browser has no key for this hub, so it cannot act on it: open the key "
    "link the hub printed in its terminal when it started."
)


def htmx_only(request: Request) -> None:
    """Refuse a POST that htmx did not send. A form on another site can post to
    localhost but cannot add this header, and these POSTs can run commands."""
    if request.headers.get("hx-request") != "true":
        raise HTTPException(status_code=403, detail="Usher accepts actions from its own pages only")


def hub_key(folder: Path) -> str:
    """The key a page needs to act on the hub (`create_app`): one per
    database, kept in `folder`, the relays' folder for it, in a file only the
    user can read, made the first time. A browser gets it once, from the link
    the hub prints when it starts, and keeps it as a cookie. A command a
    session runs has no browser: to act on the hub it would have to go and
    read this file, which no command does by accident."""
    path = folder / KEY_FILE
    found = path.read_text().strip() if path.exists() else ""
    if found:
        return found
    folder.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=folder)  # readable by the user alone
    with os.fdopen(fd, "w") as f:
        f.write(secrets.token_urlsafe(32) + "\n")
    os.replace(temp, path)
    return path.read_text().strip()


def key_cookie(port: int) -> str:
    """The cookie a browser keeps the key in: one per port, since a cookie for
    127.0.0.1 goes to every port, and a preview hub has a key of its own.
    `scripts/update-hub.sh` names it too."""
    return f"usher_key_{port}"


async def read_images(request: Request) -> list[Image]:
    """The images pasted or dropped on a reply or instruction box, sent in the
    form's `images` field. The page has already made each fit; this checks
    them again. With none, the browser sends an empty part, which arrives as
    a string, so it is read from the parsed form rather than declared."""
    images: list[Image] = []
    for upload in (await request.form()).getlist("images"):
        if not isinstance(upload, UploadFile):
            continue
        data = await upload.read()
        if not data:
            continue
        name = upload.filename or "An image"
        if upload.content_type not in IMAGE_TYPES:
            raise HubError(f"{name} is not a PNG, JPEG, GIF or WebP image.")
        if len(data) > IMAGE_LIMIT:
            raise HubError(f"{name} is {len(data) / 1e6:.1f} MB; the limit is 3.75 MB.")
        images.append(Image(upload.content_type, data))
    if len(images) > IMAGE_COUNT_LIMIT:
        raise HubError(f"{len(images)} images; send at most {IMAGE_COUNT_LIMIT} at once.")
    return images


class NoBrain:
    """For a hub with no usher agent, as in tests that do not talk to it."""

    async def ask(
        self,
        prompt: str,
        session_id: str | None,
        tools: Sequence[Tool],
        images: Sequence[ChatImage] = (),
        listener: TurnListener | None = None,
    ) -> tuple[str, str | None]:
        raise HubError("This hub has no usher agent.")

    async def close(self) -> None:
        pass


class CommitHeader:
    """Names the hub's commit on every response (COMMIT_HEADER), so a page
    drawn by an earlier hub sees it was updated, and reloads (base.html)."""

    def __init__(self, app: ASGIApp, updates: Updates) -> None:
        self.app = app
        self.updates = updates

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        commit = self.updates.commit
        if scope["type"] != "http" or not commit:
            await self.app(scope, receive, send)
            return
        header = (COMMIT_HEADER.lower().encode(), commit.encode())

        async def sending(message: Message) -> None:
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", []), header]}
            await send(message)

        await self.app(scope, receive, sending)


def create_app(
    hub: Hub,
    allowed_hosts: Sequence[str] = LOCAL_HOSTS,
    brain: Brain | None = None,
    updates: Updates | None = None,
    usher_repo: Path | None = None,
    hub_log: Path | None = None,
    key: str | None = None,
    cookie: str = key_cookie(8765),
    token_index: tokens.TokenIndex | None = None,
    pushes: push.PushOffer | None = None,
    usher_memory: Path | None = None,
    usher_transcripts: Path | None = None,
    weekly_read: bool = False,
    claude: cli.Watch | None = None,
) -> FastAPI:
    """The hub's pages. With a `key` (hub_key), every action needs it, in the
    browser's `cookie`; without one, as in tests and the demo, htmx's header
    is enough. `token_index` reads the CLI's transcripts for /tokens; by
    default, those in its own folder (`~/.claude/projects`). `pushes` is
    "push" in the bar, for Usher's own master; without it the bar has none.
    The usher agent keeps its memory in `usher_memory` (none, if None), and
    recalls past chats from its transcripts in `usher_transcripts` too.
    `weekly_read`: the usher agent's weekly read of how Usher was used
    (suggest.py), whose timer it sets as it starts, if it never did; the
    hub turns it on. `claude` watches the installed Claude Code against the
    one the hub chose as it started, for the bar's warning (cli.py); without
    it the bar has none."""
    updates = updates or Updates(commit=None)
    token_index = token_index or tokens.TokenIndex()
    usher = UsherAgent(
        hub,
        brain or NoBrain(),
        usher_repo,
        updates,
        hub_log,
        token_index,
        pushes=pushes,
        memory=usher_memory,
        transcripts=usher_transcripts,
        weekly_read=weekly_read,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        await hub.reattach()  # the sessions that ran on while no hub was up
        hub.clear_closed_work()
        hub.backfill_titles()
        usher.recover()
        usher.start()  # its timers, and what waits for it
        yield
        await usher.shutdown()
        await hub.shutdown()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.usher = usher  # for tests, and anything that needs the agent
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(allowed_hosts))
    app.add_middleware(CommitHeader, updates=updates)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.filters["markdown"] = views.markdown
    templates.env.filters["ago"] = views.ago
    templates.env.filters["clock"] = views.clock
    templates.env.filters["hour"] = views.hour
    templates.env.filters["when"] = views.when
    templates.env.filters["every"] = timers.every_words
    templates.env.filters["day"] = views.day
    templates.env.filters["home"] = views.home_path
    filters = cast("dict[str, Any]", templates.env.filters)  # for those typeshed's union lacks
    filters["clip"] = views.clip  # see globals below
    filters["checked_out"] = git.checked_out
    filters["amount"] = tokens.amount
    filters["dollars"] = tokens.dollars

    def folder(path: str) -> str:
        """A folder named as text, as you would type it (`views.home_path`)."""
        return views.home_path(Path(path)) if path.startswith("/") else path

    filters["folder"] = folder

    def span(grant: Grant) -> str:
        """How long a grant of "usher may send" lasts: "until 15:00"."""
        return grant.span(hub.clock())

    filters["span"] = span

    def hue(name: str) -> str:
        """A project's colour, as a hue for CSS, so a card, a row or a page
        shows whose it is: its own, kept for good (Hub._give_colours), so a
        project added or a task finished changes no one else's, and a
        finished task's old cards and transcript keep its colour."""
        p = hub.store.project(name)
        return str(views.hue(p.colour if p is not None else None))

    templates.env.filters["hue"] = hue

    def static(name: str) -> str:
        """A static file's address with its version in it. A browser keeps the
        files it fetched and may use them again without asking; a new address
        after each change makes it fetch the new file. On 2026-12-01 an old
        stylesheet with new markup put the card's column under the card.

        A function the templates call, not a filter: Jinja works a filter on a
        fixed name out once, when it compiles the template, so the address
        stayed the same until a restart (also on 2026-12-01)."""
        try:
            version = (HERE / "static" / name).stat().st_mtime_ns
        except OSError:
            version = 0
        return f"/static/{name}?v={version}"

    def waiting_count() -> int:
        """How many cards are in the queue, for "next card" in the top bar."""
        return len(hub.queue())

    # Jinja takes any value here; pyright reads the table's type off its defaults.
    cast("dict[str, Any]", templates.env.globals).update(
        static=static,
        reply_line=views.reply_line,
        waiting_count=waiting_count,
        # A task the usher agent's chat says was started, linked (_chat.html),
        # and a session it says the agent sent a message to.
        started_task=started_task,
        sent_to=sent_to,
        task_link=link,
        project_row=hub.store.project,
        # How long a focus block started with a click lasts, in minutes.
        block_minutes=round(BLOCK),
        # The commit this hub runs, which each page notes (base.html).
        updates=updates,
        # Whether the bar has "push" (_bar.html).
        pushes=pushes,
        # Whether the bar watches Claude Code's version (_claude.html).
        claude_watch=claude,
    )

    def keyed(request: Request) -> bool:
        """Whether the browser has the hub's key, or the hub needs none. The
        bar says when it has not (_bar.html)."""
        given = request.cookies.get(cookie, "").encode()
        return key is None or secrets.compare_digest(given, key.encode())

    def own_pages_only(request: Request) -> None:
        """Refuse a POST that is not from Usher's own pages. htmx's header
        stops a form on another site. The key stops a command a session runs,
        which can reach the hub on 127.0.0.1 but has no browser and so no key;
        these POSTs answer cards, message sessions, start tasks, merge and
        push, and update the hub."""
        htmx_only(request)
        if not keyed(request):
            raise HTTPException(status_code=403, detail=NO_KEY)

    cast("dict[str, Any]", templates.env.globals)["keyed"] = keyed
    htmx = [Depends(own_pages_only)]

    @app.get("/key/{given}")
    async def take_key(given: str) -> Response:  # pyright: ignore[reportUnusedFunction]
        """The link the hub prints when it starts: the browser keeps the key,
        and goes on to the overview."""
        if key is None or not secrets.compare_digest(given.encode(), key.encode()):
            raise HTTPException(status_code=403, detail="That is not this hub's key.")
        response = RedirectResponse("/overview", status_code=303)
        response.set_cookie(cookie, key, max_age=KEY_DAYS * 86400, httponly=True, samesite="strict")
        return response

    def render(request: Request, name: str, context: dict[str, Any]) -> HTMLResponse:
        return templates.TemplateResponse(request, name, context)

    def focus_swap(request: Request, context: dict[str, Any], same: bool = False) -> HTMLResponse:
        """The focus fragment that replaces the view on screen, and the bar
        over it, swapped out of band. The address says what the page follows
        (`following`): a session's page stays the session's; on the card page
        it goes back to /, so a reload after /projects/<name>/card shows the
        next card. Not when the `same` card is drawn again: then the address
        stays, and a reload shows that card."""
        response = render(request, "_focus.html", {**context, "oob": True})
        project: ProjectRow | None = context.get("project")
        if project is not None and context["follows"]:
            response.headers["HX-Replace-Url"] = link(project.name)
        elif not same:
            response.headers["HX-Replace-Url"] = "/"
        return response

    def following(request: Request) -> str | None:
        """The session whose page a request came from. htmx names the page's
        address in every request (HX-Current-URL), and a session's page is
        /projects/<name>, kept so by focus_swap. None from the card page, or
        from /projects/<name>/card, which goes on through the queue."""
        path = urlsplit(request.headers.get("hx-current-url", "")).path
        if not path.startswith("/projects/"):
            return None
        name = unquote(path.removeprefix("/projects/"))
        return name if "/" not in name and hub.store.project(name) is not None else None

    def session_card(name: str) -> CardRow | None:
        """The card a session's page shows: its next in the queue, else any
        of its cards still open, since on its own page one set aside or held
        back is still its latest word. None for a finished task."""
        mine = hub.store.open_cards(name) if name in hub.names else []
        return (hub.card_for(name) or mine[0]) if mine else None

    def card_of(name: str, card_id: str | int | None) -> CardRow | None:
        """The card `card_id` names, if it is `name`'s."""
        text = "" if card_id is None else str(card_id)
        card = hub.store.card(int(text)) if text.isdigit() else None
        return card if card is not None and card.project == name else None

    async def moved_on(
        request: Request, done: CardRow | None = None, elsewhere: bool = False, **extra: Any
    ) -> HTMLResponse:
        """What shows once the card on screen, `done`, is dealt with. On a
        session's page, the session, at work on what you said or with its next
        card, while it is there and the card is done with. A card only put off
        (skipped, set aside) goes on to the queue's next, as on the card page.
        The queue's next is its first card, or, for a card that moved on
        `elsewhere` (answered from the overview, merged into a newer one), its
        project's next first."""
        name = following(request)
        now = hub.store.card(done.id) if done is not None else None
        put_off = now is not None and now.state is CardState.OPEN
        if name is not None and name in hub.names and not put_off:
            return focus_swap(request, await session_view(name, **extra))
        card = next_after(done) if elsewhere else hub.next_card()
        return focus_swap(request, await next_view(card, **extra))

    def block_session() -> str | None:
        """During a focus block with no card in the queue, the session of its
        repo to watch meanwhile: one at work, the latest active first, else
        the latest active. None with no block, or when each has a card (set
        aside with "not now", say)."""
        rows = [
            r.project
            for r in hub.overview()
            if not r.outside and session_card(r.project.name) is None
        ]
        if hub.focus() is None or not rows:
            return None
        busy = [p for p in rows if p.state is RunState.WORKING]
        return max(busy or rows, key=lambda p: p.last_activity_at or 0.0).name

    async def next_view(card: CardRow | None, **extra: Any) -> dict[str, Any]:
        """The queue's `card`; or, with none during a focus block, its
        session's page, at work, where the next one comes."""
        name = block_session() if card is None else None
        if name is not None:
            return await session_view(name, **extra)
        return await queue_view(card, **extra)

    async def again(
        request: Request, card_id: int | None, error: str = "", **extra: Any
    ) -> HTMLResponse:
        """The card on screen drawn again, with why its button did nothing;
        or, once it is done with, what comes next, with that said over it."""
        card = hub.store.card(card_id) if card_id is not None else None
        if card is None or card.state is not CardState.OPEN:
            return await moved_on(request, card, elsewhere=True, notice=error)
        project = hub.store.project(card.project)
        follows = following(request) is not None
        context = await view_context(project, card, follows, error=error, **extra)
        return focus_swap(request, context, same=True)

    def unsent(response: HTMLResponse) -> HTMLResponse:
        """Say in a header that the message did not go, for the page to keep
        the comments on the changes that went with it (comments.js)."""
        response.headers["X-Usher-Unsent"] = "yes"
        return response

    async def read_transcript(project: ProjectRow, live: bool = False) -> list[views.Entry]:
        """The project's conversation, or none if it cannot be read: a card or
        page without it is better than no card at all. `live`: for a poll,
        which may get a read of a moment ago (views.READ_SHARE)."""
        if not project.session_id:
            return []
        try:
            return await asyncio.to_thread(
                views.transcript, project.session_id, project.path, live=live
            )
        except Exception:
            log.exception("%s: could not read the transcript", project.name)
            return []

    def waiting_context() -> dict[str, Any]:
        """What the card page says about the queue: the focus, and the cards
        set aside with "not now"."""
        focus = hub.focus()
        focused = None
        if focus is not None:
            focused = next((r for r in hub.overview() if r.project.name == focus.project), None)
        return {
            "focus": focus,
            "focused": focused,
            "parked": hub.parked(),
            "snoozes": SNOOZES,
        }

    def session_status(p: ProjectRow) -> str:
        """What the session is doing: its page says it under its latest turn
        while no card says it, and its bar heeds it."""
        if p.name not in hub.names:
            return "finished"
        if hub.is_stopping(p.name):
            return "stopping"
        if p.state is RunState.WORKING:
            # Its turn ended, but background work it started runs on.
            return "background" if p.progress is not None else "working"
        if p.state is RunState.ERROR:
            return "error"
        if not p.session_id:
            return "new"
        return "closed" if p.closed else "idle"

    def state_line(p: ProjectRow, status: str, turns: Sequence[views.Turn]) -> str:
        """What the line under a session's turns says (_live.html's `state`),
        as its poll compares it: the status, and "unread" when a session that
        has a transcript shows none of it at rest, as when it could not be
        read."""
        resting = status not in BUSY
        return f"{status} unread" if p.session_id and not turns and resting else status

    def poller(
        p: ProjectRow, shown: views.Drawn, status: str, card: CardRow | None, marked: int | None
    ) -> dict[str, Any] | None:
        """A session's page's one poll (`session_poll`): where it asks, saying
        what the page shows, and how often. Every second while the session
        works or starts; every two while a card waits on you or it rests, as
        then only a card coming or going, or a message, changes it. None for
        a finished task, as nothing does."""
        if status == "finished":
            return None
        query: dict[str, Any] = {**asdict(shown), "card": card.id if card is not None else ""}
        if marked is not None:
            query["marked"] = marked
        busy = card is None and status in (*BUSY, "new")
        url = f"/fragments/live/{quote(p.name, safe='')}?{urlencode(query)}"
        return {"url": url, "every": "1s" if busy else "2s"}

    async def view_context(
        project: ProjectRow | None,
        card: CardRow | None,
        follows: bool,
        old: CardRow | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        """What the card page and a session's page show (_focus.html): the
        session's conversation, and its card under it if one is on screen. On
        the card page (`follows` false), the queue's next card, and nothing
        without one; on a session's page, the session, card or none, kept up
        to date by one poll (`poll`). `old`, a card the session raised long
        ago, marks the turn it came from."""
        # `card_page`: the bar over the page is the card page's (see _bar.html).
        context: dict[str, Any] = {
            "project": project,
            "card": card,
            "card_page": True,
            "follows": follows,
            **waiting_context(),
            **extra,
        }
        if project is None:
            return context
        reply = card.body if card is not None and card.kind is Kind.REPLY else ""
        turns = views.session_turns(await read_transcript(project), reply)
        marked = views.card_turn(turns, old.body) if old is not None else None
        talk = views.conversation(turns, start=marked)
        status = session_status(project)
        shown = views.drawn(turns, talk.earlier, state_line(project, status, turns))
        context.update(
            more=sum(1 for c in hub.queue() if card is None or c.id != card.id),
            takeover=views.takeover_command(project.path, project.session_id),
            # A message the session never got: not a turn it finished, and
            # the transcript's last message, before it, is not what you said.
            lost=card is not None and card.kind is Kind.REPLY and LOST in card.body,
            talk=talk,
            marked=marked,
            status=status,
            line=shown.line,
            poll=poller(project, shown, status, card, marked) if follows else None,
        )
        if follows and card is None and status != "finished":
            # Its box for the next message, and what else is there meanwhile.
            context.update(
                p=project, busy=hub.is_working(project.name), next_box=True, m=meanwhile(project)
            )
        if card is None:
            return context
        if card.kind is Kind.REPLY:
            # Project files the reply links to, shown in a column beside it.
            files = await asyncio.to_thread(
                views.read_artifacts, card.body, project.path, project.name
            )
            context.update(artifacts=files)
        if card.kind is Kind.PERMISSION:
            context.update(
                perm=views.permission_view(card.body),
                live=hub.is_waiting_for(card.id),
                # "Always allow in this repo": the rules it would keep, to
                # edit first, unless the editor is drawn again with yours.
                allow=hub.suggested_rules(card),
                repo=hub.repo_of(card.project),
                repo_rules=len(hub.rules_for(card.project)),
            )
        return context

    def meanwhile(p: ProjectRow) -> dict[str, Any]:
        """What a session's page says under its turns while no card is on
        screen (_meanwhile.html): the messages queued for it; and, during a
        focus block on it, the other cards of its repo, or that nothing else
        needs you, with how long turns here usually take."""
        focused = hub.in_focus(p.name)
        turns = hub.turn_range(p.name) if focused else None
        m: dict[str, Any] = {
            "held": [q for q in hub.held() if q.project == p.name],
            "busy": hub.is_working(p.name),
            "focused": focused,
            "others": sum(1 for c in hub.queue() if c.project != p.name) if focused else 0,
            "turns": views.minutes_between(*turns) if turns is not None else "",
        }
        m["version"] = _version(sorted(m.items()))
        return m

    @app.get("/fragments/meanwhile/{name}", response_class=HTMLResponse)
    async def meanwhile_fragment(request: Request, name: str, v: str = "") -> Response:  # pyright: ignore[reportUnusedFunction]
        """Polled from a session's page; nothing (204) while unchanged."""
        p = _stored_or_404(hub, name)
        m = meanwhile(p)
        if v == m["version"]:
            return Response(status_code=204)
        return render(request, "_meanwhile.html", {"project": p, "m": m})

    async def queue_view(card: CardRow | None, **extra: Any) -> dict[str, Any]:
        """The card page: `card`, the queue's, in its session's view."""
        project = hub.store.project(card.project) if card is not None else None
        return await view_context(project, card, False, **extra)

    async def session_view(name: str, **extra: Any) -> dict[str, Any]:
        """A session's own page, with its card if one is open."""
        return await view_context(hub.store.project(name), session_card(name), True, **extra)

    def overview_context() -> dict[str, Any]:
        """What the overview's rows and its line of where things stand show:
        the focus, what came in during the one that ended, and the cards set
        aside. The counts leave out the rows a focus folds away."""
        rows = hub.overview()
        counts = {s: sum(1 for r in rows if r.status is s and not r.outside) for s in Status}
        return {
            "rows": rows,
            "counts": counts,
            # The repos in usher.toml's order, for grouping the rows by repo.
            "repo_order": {name: i for i, name in enumerate(hub.names)},
            "focus": hub.focus(),
            "over": hub.block_over(),
            "parked": hub.parked(),
            "timers": hub.store.timers(),  # the usher agent's, still to fire
        }

    def usher_view(start: int | None = None) -> dict[str, Any]:
        """The chat: its latest rows, or every row from `start` on, by day;
        and where the rows before those start, for "earlier messages"."""
        rows, earlier = usher.shown(start)
        return {
            "rows": rows,
            "lines": views.chat_items(rows, hub.clock()),
            "busy": usher.busy,
            "version": usher.version(start),
            "start": start,
            "earlier": earlier,
        }

    def usher_log(
        request: Request, error: str | None = None, start: int | None = None
    ) -> HTMLResponse:
        context = {"usher": usher_view(start), "error": error}
        response = render(request, "_usher_log.html", context)
        if error:  # the message stays in its box (_usher.html)
            response.headers["X-Usher-Refused"] = "true"
        return response

    def usher_said(asked: int) -> dict[str, Any]:
        """The card page's line under its box to the usher agent: the
        answer to the message sent from it, one line until opened; or, while
        it waits for the answer before it, that it waits."""
        rows = usher.answer(asked)
        said = [r for r in rows if r.role in ("usher", "note")]
        reply = said[-1] if said else None
        line = views.first_line(reply.text) if reply else ""
        question = usher.asked(asked)
        waiting = question is not None and question.role == WAITING
        return {
            "asked": asked,
            "waiting": waiting,
            "question": question.text if question else "",
            "rows": rows,
            "reply": reply,
            "line": line,
            "line_html": views.first_line_inline(reply.text) if reply else "",
            # The tasks it started lead the line, each a link to its task.
            "started": [t for t in map(started_task, rows) if t],
            # More than its first line to show: what it changed or proposed,
            # or a reply of more than one line.
            "more": reply is not None and (len(rows) > 1 or len(views.word_lines(reply.text)) > 1),
            "proposals": sum(
                1 for r in rows if r.role == "proposal" and r.payload.get("status") == "open"
            ),
            "busy": reply is None and (usher.busy or waiting),
            "version": usher.version(),
        }

    def usher_ask(
        request: Request, asked: int | None, error: str | None = None, draft: str = ""
    ) -> HTMLResponse:
        """The card page's box to the usher agent, with its line under it.
        Its names are its own: the bar it sits in has the card's `error`."""
        said = usher_said(asked) if asked is not None else None
        context = {"said": said, "ask_error": error, "ask_draft": draft}
        return render(request, "_usher_ask.html", context)

    def overview_status(context: dict[str, Any]) -> tuple[str, str]:
        """The overview's changing parts as out-of-band swaps, and a version of
        them, so a poll that would change nothing can be answered with nothing."""
        html = templates.env.get_template("_overview_status.html").render(context)
        return html, _version(html)

    def poller_html(version: str) -> str:
        """The overview's poller, swapped out of band, asking from `version` on."""
        return templates.env.get_template("_poller.html").render(version=version, oob=True)

    # Updating Usher itself

    @app.get("/healthz")
    async def healthz() -> dict[str, str | None]:  # pyright: ignore[reportUnusedFunction]
        """For the supervisor: the hub is up, and runs this commit."""
        return {"commit": updates.commit}

    async def update_context(request: Request) -> dict[str, Any]:
        """The bar's word on updating: a page older than the hub, an update
        under way or failed, or the button for what is new; and a version of
        it, so a poll that would change nothing is answered with nothing.

        After a failed update the button would offer the very commit that
        failed, so then it is "update failed · retry". A newer commit, a fix
        perhaps, brings the button back, and the failure is not news."""
        page = request.headers.get(PAGE_HEADER, "")
        new = await updates.new()
        retry = updates.failed is not None and bool(new) and new[0][0] == updates.failed
        u: dict[str, Any] = {
            "stale": bool(page) and page != updates.commit,
            "requested": updates.requested,
            "note": updates.note if retry or updates.failed is None else None,
            "retry": retry,
            "count": len(new),
            "new": [f"{sha[:7]} {subject}" for sha, subject in new[:NEW_LIMIT]],
            "more": max(0, len(new) - NEW_LIMIT),
        }
        u["version"] = _version(sorted(u.items()))
        return {"u": u}

    @app.get("/fragments/update", response_class=HTMLResponse)
    async def update_fragment(request: Request, v: str = "") -> Response:  # pyright: ignore[reportUnusedFunction]
        """Polled from the bar; nothing (204) while it has not changed, so the
        button's tooltip, which lists what is new, stays open."""
        context = await update_context(request)
        if v == context["u"]["version"]:
            return Response(status_code=204)
        return render(request, "_update.html", context)

    @app.post("/update", dependencies=htmx, response_class=HTMLResponse)
    async def update(request: Request) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """ "update" in the bar: restart on the branch's latest commit once
        nothing is in the middle of anything, the usher agent included."""
        updates.request(lambda: hub.quiet() and not usher.busy and not git_work)
        return render(request, "_update.html", await update_context(request))

    async def claude_context() -> dict[str, Any]:
        """The bar's word on Claude Code (_claude.html): an installed `claude`
        newer than the one sessions run, or one that did not run, with what
        to do, and "restart Usher" where "update" can restart it; a version
        of it, as for updating."""
        c: dict[str, Any] = {}
        alert = await asyncio.to_thread(claude.warning) if claude is not None else None
        if alert is not None:
            c = {
                "short": alert.short,
                "detail": alert.detail,
                "restart": alert.restart and updates.offered,
            }
        c["version"] = _version(sorted(c.items()))
        return {"c": c}

    @app.get("/fragments/claude", response_class=HTMLResponse)
    async def claude_fragment(request: Request, v: str = "") -> Response:  # pyright: ignore[reportUnusedFunction]
        """Polled from the bar; nothing (204) while it has not changed."""
        context = await claude_context()
        if v and v == context["c"]["version"]:
            return Response(status_code=204)
        return render(request, "_claude.html", context)

    # A merge, a push or a pull request the hub makes for a click, each named
    # while it runs: an update waits for them, since a restart midway would cut
    # a fetch, a merge or a push short.
    git_work: list[str] = []

    @asynccontextmanager
    async def doing(what: str) -> AsyncGenerator[None]:
        git_work.append(what)
        try:
            yield
        finally:
            git_work.remove(what)

    # Pushing Usher's own master

    async def push_context() -> dict[str, Any]:
        """The bar's word on pushing (_push.html): the button while the branch
        has commits its upstream lacks, with the question it asks first;
        "pushing…"; what the last push said; or that the branch and its
        upstream have each moved on. A version of it, as for updating."""
        if pushes is None:
            return {"s": {}}
        now = await pushes.look()
        s: dict[str, Any] = {"name": pushes.name, "branch": pushes.branch}
        s["pushing"] = pushes.pushing
        s["failed"] = pushes.failed(now)
        s["pushed"] = pushes.pushed()
        if now is not None and now.ahead:
            into, upstream = now.target.into, now.target.upstream
            ahead, behind = push.commit_count(now.ahead), push.commit_count(now.behind)
            listed = [f"{sha[:7]} {subject}" for sha, subject in now.commits]
            more = now.ahead - len(listed)
            commits = "\n".join(listed) + (f"\nand {more} more" if more > 0 else "")
            where = f" ({now.url})" if now.url else ""
            if now.parted:
                s["parted"] = (
                    f"{into} and {upstream} have diverged: {into} has {ahead} that {upstream}"
                    f" lacks, and {upstream} has {behind} that {into} lacks, as of the last"
                    f" fetch, so it is not pushed. Merge {upstream} into {into} in"
                    f" {views.home_path(pushes.checkout)}, then push."
                )
            else:
                s["count"] = now.ahead
                s["question"] = (
                    f"Push {ahead} of {pushes.name}'s {into} to {upstream}{where}?\n\n{commits}"
                )
                s["tooltip"] = (
                    f"Push {pushes.name}'s {into} to {upstream}{where}: {ahead} it lacks, as of"
                    f" the last fetch. It asks first, and pushes nothing if {upstream} has"
                    f" moved on.\n\n{commits}"
                )
        s["version"] = _version(sorted(s.items()))
        return {"s": s}

    @app.get("/fragments/push", response_class=HTMLResponse)
    async def push_fragment(request: Request, v: str = "") -> Response:  # pyright: ignore[reportUnusedFunction]
        """Polled from the bar; nothing (204) while it has not changed."""
        context = await push_context()
        if v and v == context["s"].get("version"):
            return Response(status_code=204)
        return render(request, "_push.html", context)

    @app.post("/push", dependencies=htmx, response_class=HTMLResponse)
    async def push_master(request: Request) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """ "push" in the bar, once you said yes to its question: push the
        branch to its upstream as it is, or say why not."""
        if pushes is None:
            raise HTTPException(status_code=404)
        async with doing("the bar's push"):
            done = await pushes.push()
        if done is not None:
            payload = {"repo": str(pushes.checkout), "branch": pushes.branch, "said": done.said}
            kind = "pushed" if done.ok else "push_failed"
            hub.store.log(None, kind, {**payload, "by": "bar"}, hub.clock())
            (log.info if done.ok else log.warning)("push from the bar: %s", done.said)
        return render(request, "_push.html", await push_context())

    # Focus

    @app.get("/", response_class=HTMLResponse)
    async def focus(request: Request, card: str = "") -> Response:  # pyright: ignore[reportUnusedFunction]
        """The card page: the queue's first card; or `card`, which "next card"
        opened (`after_card`), for as long as the page's poll would leave it
        on screen, so a reload stays on it. Done with, it gives way to the
        queue's first."""
        if card:
            opened = hub.store.card(int(card)) if card.isdecimal() else None
            if opened is None or opened.project not in hub.names or not stays(opened):
                return RedirectResponse("/", status_code=303)
            return render(request, "focus.html", await queue_view(opened))
        return await first_card(request)

    @app.get("/next")
    async def after_card(after: str = "") -> RedirectResponse:  # pyright: ignore[reportUnusedFunction]
        """ "next card" in the bar over a card, `after`: the one after it in
        the queue as it is at the click, not as the page was drawn. It goes
        to an address that names the card it found, so a reload does not
        move on again."""
        card = hub.card_after(int(after) if after.isdecimal() else None)
        return RedirectResponse(f"/?card={card.id}" if card else "/", status_code=303)

    async def first_card(request: Request) -> Response:
        card = hub.next_card()
        name = block_session() if card is None else None
        if name is not None:  # a focus block with no card: its session, at work
            return RedirectResponse(link(name), status_code=303)
        return render(request, "focus.html", await queue_view(card))

    @app.get("/projects/{name}/card", response_class=HTMLResponse)
    async def project_card(request: Request, name: str) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """One project's next card, linked from the overview. Answering it goes
        on to the next card in the whole queue, as on the focus page."""
        _project_or_404(hub, name)
        card = hub.card_for(name)
        if card is None:
            notice = f"{name} has no card waiting."
            return render(request, "focus.html", await queue_view(hub.next_card(), notice=notice))
        return render(request, "focus.html", await queue_view(card))

    @app.get("/projects/{name}", response_class=HTMLResponse)
    async def session_page(request: Request, name: str, card: str = "") -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """A session's page: its conversation, which grows while it works,
        and its card in place once its turn ends. Answering the card stays
        here, to watch it work on what you said. With `card`, a card it
        raised long ago, as "old cards" links it, the page opens at the turn
        the card came from. A finished task's too. Where the overview's rows
        and the usher agent's links to a task go."""
        _stored_or_404(hub, name)
        context = await session_view(name, old=card_of(name, card))
        return render(request, "focus.html", context)

    @app.get("/projects/{name}/transcript")
    async def transcript(name: str, card: int | None = None) -> RedirectResponse:  # pyright: ignore[reportUnusedFunction]
        """Where a session's transcript was, before its page showed it."""
        _stored_or_404(hub, name)
        query = f"?card={card}" if card is not None else ""
        return RedirectResponse(link(name) + query, status_code=303)

    @app.get("/fragments/live/{name}", response_class=HTMLResponse)
    async def session_poll(  # pyright: ignore[reportUnusedFunction]
        request: Request,
        name: str,
        first: int = 0,
        turn: int = -1,
        steps: int = 0,
        pending: int = 0,
        waiting: int = 0,
        line: str = "",
        card: str = "",
        marked: int | None = None,
    ) -> Response:
        """A session's page's one poll (`poller`), which says what the page
        shows: the card on screen, and the turns and the line under them
        (views.Drawn). The card done with, or one come: the whole view again,
        in place of the page's. Else, with no card on screen, only what
        changed in the turns and the line (_live_update.html), or nothing;
        a card on screen waits on you, so its turns do not change."""
        p = _stored_or_404(hub, name)
        shown = card_of(name, card)
        now = session_card(name)
        if (now.id if now else None) != (shown.id if shown else None):
            response = focus_swap(request, await view_context(p, now, True))
            response.headers["HX-Retarget"] = "#focus"
            response.headers["HX-Reswap"] = "outerHTML"
            return response
        if shown is not None:
            return Response(status_code=204)
        turns = views.turns(await read_transcript(p, live=True))
        status = session_status(p)
        was = views.Drawn(first, turn, steps, pending, waiting, line)
        change = views.update(turns, was, state_line(p, status, turns))
        if change is None:
            return Response(status_code=204)
        context = {
            "project": p,
            "was": was,
            "u": change,
            "marked": marked,
            "poll": poller(p, change.now, status, None, marked),
        }
        return render(request, "_live_update.html", context)

    @app.get("/fragments/turns/{name}", response_class=HTMLResponse)
    async def earlier_turns(request: Request, name: str, to: int = 0) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """The last of a session's turns before turn `to`, which its page left
        out, for its "earlier turns", with that button again for any before
        them (views.earlier_turns)."""
        p = _stored_or_404(hub, name)
        talk = views.earlier_turns(views.turns(await read_transcript(p)), to)
        return render(request, "_turns.html", {"project": p, "talk": talk})

    @app.get("/fragments/focus", response_class=HTMLResponse)
    async def focus_fragment(request: Request, shown: str = "") -> Response:  # pyright: ignore[reportUnusedFunction]
        """The card page's poll: the next card, but only when the one on
        screen is done with: a card you are reading or typing into is never
        swapped away under you. One set aside with "not now", say by the usher
        agent you asked from the bar, is done with for now. (A session's page
        has a poll of its own, `session_poll`.)"""
        current = hub.store.card(int(shown)) if shown.isdigit() else None
        if current is not None and stays(current):
            return Response(status_code=204)
        card = next_after(current)
        if card is None and not shown and block_session() is None:
            return Response(status_code=204)
        return focus_swap(request, await next_view(card))

    def stays(card: CardRow) -> bool:
        """Whether a card on the card page is still to be dealt with there:
        open, and not set aside. One a focus block holds back stays."""
        return card.state is CardState.OPEN and all(c.id != card.id for c in hub.parked())

    def next_after(done: CardRow | None) -> CardRow | None:
        """The card to show once `done` is no longer open: its project's next
        card first, as when a newer message merged into it, then the queue's."""
        same = hub.next_card(done.project) if done is not None else None
        return same or hub.next_card()

    @app.post("/cards/{card_id}/snooze", dependencies=htmx, response_class=HTMLResponse)
    async def snooze(  # pyright: ignore[reportUnusedFunction]
        request: Request, card_id: int, minutes: Annotated[float, Form()] = 0
    ) -> HTMLResponse:
        """ "Not now": the card leaves the queue for a while; the next one shows,
        from a session's page too (`moved_on`). Registered before the route
        for the other actions, which would take it."""
        try:
            hub.snooze(card_id, minutes)
        except HubError as e:
            return await again(request, card_id, str(e))
        return await moved_on(request, hub.store.card(card_id))

    @app.post("/cards/{card_id}/bring-back", dependencies=htmx, response_class=HTMLResponse)
    async def bring_back(card_id: int) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """ "Bring back now", from an open row on the overview: a card set aside
        with "not now", or skipped, goes back to its place in the queue. The
        answer is the overview's changing parts, as a poll brings them, so the
        row shows it at once; a card that stopped waiting meanwhile is simply
        gone from them. Registered before the route for the card's buttons."""
        with contextlib.suppress(HubError):
            hub.bring_back(card_id)
        html, version = overview_status(overview_context())
        return HTMLResponse(html + poller_html(version))

    @app.post("/cards/{card_id}/merge-and-close", dependencies=htmx, response_class=HTMLResponse)
    async def merge_and_close(request: Request, card_id: int) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """A task card's "Merge and close": its session merges, and Usher
        checks the merge, then removes the task; a task merged already goes
        at once. On the task's page, the page stays to watch it merge.
        Registered before the route for the other buttons."""
        try:
            finished = await hub.merge_and_close(card_id)
        except (HubError, CardError) as e:
            return await again(request, card_id, str(e))
        card = hub.store.card(card_id)
        name = card.project if card else ""
        notice = (
            f"{name} was merged already, so it is finished: its worktree and branch are removed."
            if finished
            else f"{name} is merging. Usher removes the task once it has checked the merge."
        )
        return await moved_on(request, card, notice=notice)

    @app.post("/cards/{card_id}/discard", dependencies=htmx, response_class=HTMLResponse)
    async def discard(request: Request, card_id: int) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """A task card's "Discard", once the page has asked: the task's work
        is thrown away, with its session, worktree and branch."""
        card = hub.store.card(card_id)
        if card is None:
            raise HTTPException(status_code=404)
        task = hub.store.project(card.project)
        try:
            at = await hub.discard_task(card.project)
        except HubError as e:
            return await again(request, card_id, str(e))
        branch = task.branch if task else ""
        notice = f"Discarded {card.project}: its worktree and its branch {branch} are deleted."
        if at:
            notice += (
                f" The branch was at {at[:10]}, which git keeps for a while if you want it back."
            )
        return await moved_on(request, card, notice=notice)

    @app.post("/cards/{card_id}/allow-repo", dependencies=htmx, response_class=HTMLResponse)
    async def allow_in_repo(  # pyright: ignore[reportUnusedFunction]
        request: Request, card_id: int, rules: Annotated[str, Form()] = ""
    ) -> HTMLResponse:
        """A permission card's "Always allow in this repo", with the rules as
        you saw and perhaps edited them: kept for the card's repo, and its
        request allowed. A rule that does not read comes back in the editor,
        with why. Registered before the route for the other buttons."""
        try:
            done = hub.allow_in_repo(card_id, rules)
        except (HubError, CardError) as e:
            return await again(request, card_id, str(e), rules_draft=rules)
        notice = (
            f"Allowed. {done.repo} and its tasks are not asked again for {', '.join(done.rules)}."
        )
        if not done.covers:
            notice += " That does not cover this request, so it was allowed this once."
        if done.others:
            waiting = "question" if done.others == 1 else "questions"
            notice += f" It also allowed {done.others} other {waiting} waiting in {done.repo}."
        return await moved_on(request, hub.store.card(card_id), notice=notice)

    @app.post("/cards/{card_id}/{action}", dependencies=htmx, response_class=HTMLResponse)
    async def act(  # pyright: ignore[reportUnusedFunction]
        request: Request,
        card_id: int,
        action: str,
        text: Annotated[str, Form()] = "",
        dismiss: Annotated[str, Form()] = "",
    ) -> HTMLResponse:
        try:
            chosen = Action(action)
        except ValueError:
            raise HTTPException(status_code=404) from None
        if chosen not in BUTTON_ACTIONS:
            raise HTTPException(status_code=404)
        sent: list[Image] = []
        try:
            sent = await read_images(request)
            hub.act(card_id, chosen, text, sent)
        except (HubError, CardError) as e:
            card = hub.store.card(card_id)
            if card is not None and card.state is CardState.OPEN:
                return unsent(await again(request, card_id, str(e), draft=text))
            if dismiss:  # a dead permission card, dismissed on purpose: nothing to report
                return await moved_on(request, card, elsewhere=True)
            # The card moved on, for example answered from the overview. Give
            # back what was typed, since it went nowhere.
            said = " ".join(s for s in (text.strip(), images_note(len(sent))) if s)
            notice = f"{e} Your reply was not sent: {said}" if said else str(e)
            return unsent(await moved_on(request, card, elsewhere=True, notice=notice))
        return await moved_on(request, hub.store.card(card_id))

    @app.post("/focus", dependencies=htmx, response_class=HTMLResponse)
    async def stay(  # pyright: ignore[reportUnusedFunction]
        request: Request,
        project: Annotated[str, Form()],
        card: Annotated[str, Form()] = "",
    ) -> HTMLResponse:
        """ "focus 90 min": start a focus block on the project's repo. From the
        bar over a card, the card stays on screen; from an overview row, the
        row's session opens, with its card if it has one."""
        _project_or_404(hub, project)
        hub.set_focus(project)
        if on_overview(request):
            return HTMLResponse("", headers={"HX-Redirect": link(project)})
        return await again(request, int(card) if card.isdigit() else None)

    def on_overview(request: Request) -> bool:
        return urlsplit(request.headers.get("hx-current-url", "")).path == "/overview"

    def overview_again() -> HTMLResponse:
        """The overview's changing parts, as its poll brings them."""
        html, version = overview_status(overview_context())
        return HTMLResponse(html + poller_html(version))

    @app.post("/focus/leave", dependencies=htmx, response_class=HTMLResponse)
    async def leave(  # pyright: ignore[reportUnusedFunction]
        request: Request, card: Annotated[str, Form()] = ""
    ) -> HTMLResponse:
        """ "end": the focus block ends now, and every card is in the queue again."""
        hub.clear_focus()
        if on_overview(request):
            return overview_again()
        return await again(request, int(card) if card.isdigit() else None)

    @app.post("/focus/extend", dependencies=htmx, response_class=HTMLResponse)
    async def extend(request: Request) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """ "+30 min", on the focus block that runs or the one that just
        ended. The answer is the bar's notes, so nothing on the page moves."""
        with contextlib.suppress(HubError):  # no focus was ever set
            hub.extend_focus(30)
        return render(request, "_timers.html", timers_context(request))

    @app.post("/focus/seen", dependencies=htmx, response_class=HTMLResponse)
    async def block_seen(request: Request) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """ "ok" on a focus block that ended: put it away."""
        hub.see_block()
        if on_overview(request) and request.headers.get("hx-target") != "timer-notes":
            return overview_again()
        return render(request, "_timers.html", timers_context(request))

    @app.post("/focus/peek", dependencies=htmx)
    async def peek() -> Response:  # pyright: ignore[reportUnusedFunction]
        """The overview's rows of held projects were opened (overview.js)."""
        hub.peeked()
        return Response(status_code=204)

    # Overview

    @app.get("/overview", response_class=HTMLResponse)
    async def overview(request: Request) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        context = overview_context()
        _, version = overview_status(context)
        # The chat has a poll of its own; the rows' poll leaves it out.
        context.update(version=version, usher=usher_view())
        return render(request, "overview.html", context)

    @app.get("/fragments/overview", response_class=HTMLResponse)
    async def overview_fragment(request: Request, v: str = "") -> Response:  # pyright: ignore[reportUnusedFunction]
        """What changed on the overview since version `v`, or nothing: rows
        swapped every 2 seconds would close tooltips and lose a selection."""
        html, version = overview_status(overview_context())
        if v == version:
            return Response(status_code=204)
        return HTMLResponse(html + poller_html(version))

    @app.get("/fragments/log/{name}", response_class=HTMLResponse)
    async def row_log(request: Request, name: str, v: str = "") -> Response:  # pyright: ignore[reportUnusedFunction]
        """An open row's recent history, from its transcript: asked for when
        the row opens and every few seconds while it stays open, and nothing
        when it has not changed since version `v`, so a selection in it lasts."""
        p = _project_or_404(hub, name)
        lines = views.recent(views.turns(await read_transcript(p))) if p.session_id else []
        session = bool(p.session_id)
        version = _version((lines, session))
        if v == version:
            return Response(status_code=204)
        context = {"p": p, "lines": lines, "session": session, "log_version": version}
        return render(request, "_log.html", context)

    def instruct_form(
        request: Request, project: ProjectRow, context: dict[str, Any]
    ) -> HTMLResponse:
        """A row's instruction box, as sending left it: Send is off while the
        turn it started runs, until the poll turns it back on."""
        busy = hub.is_working(project.name)
        next_box = following(request) == project.name
        return render(
            request, "_instruct.html", {"p": project, "busy": busy, "next_box": next_box, **context}
        )

    # The usher agent

    @app.get("/fragments/usher", response_class=HTMLResponse)
    async def usher_fragment(  # pyright: ignore[reportUnusedFunction]
        request: Request, v: str = "", asked: int | None = None, start: int | None = None
    ) -> Response:
        """The chat, when it changed since version `v`: its latest rows, or,
        with `start`, every row from that one on, as "earlier messages" loads
        them. With `asked`, the card page's line, with what followed that
        message."""
        if v == usher.version(None if asked is not None else start):
            return Response(status_code=204)
        if asked is not None:
            return render(request, "_usher_said.html", {"said": usher_said(asked)})
        return usher_log(request, start=start)

    @app.post("/usher/say", dependencies=htmx, response_class=HTMLResponse)
    async def usher_say(  # pyright: ignore[reportUnusedFunction]
        request: Request, text: Annotated[str, Form()] = "", view: str = ""
    ) -> HTMLResponse:
        """A message to the usher agent, from the overview's chat, with any
        images pasted in its box, or, with `view=line`, the card page's box,
        which shows the answer in a line."""
        try:
            asked = usher.say(text, await read_images(request))
        except HubError as e:
            if view == "line":
                return usher_ask(request, None, str(e), text)
            return usher_log(request, str(e))
        if view == "line":
            return usher_ask(request, asked)
        return usher_log(request)

    @app.post("/usher/brief", dependencies=htmx, response_class=HTMLResponse)
    async def usher_brief(request: Request) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        try:
            usher.brief()
        except HubError as e:
            return usher_log(request, str(e))
        return usher_log(request)

    @app.post("/usher/new", dependencies=htmx, response_class=HTMLResponse)
    async def usher_new(request: Request) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        if usher.busy:
            return usher_log(request, "Wait for the usher agent's answer first.")
        usher.new_chat()
        return usher_log(request)

    # The usher agent's memory

    def memory_view() -> dict[str, Any]:
        """Its memory, for its page: the text, its version (an edit sends it
        back), how long it is of what the agent may keep, where it is kept,
        and when it last changed, and by whom."""
        text = usher.memory()
        changed = usher.memory_changed()
        return {
            "m": {
                "text": text,
                "version": memory.version(text) if text is not None else "",
                "size": len(text or ""),
                "limit": memory.LIMIT,
                "path": usher.memory_file,
                "changed": changed[0] if changed else None,
                "by": "you" if changed and changed[1] == "you" else "the usher agent",
            }
        }

    @app.get("/usher/memory", response_class=HTMLResponse)
    async def memory_page(request: Request) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """The usher agent's memory, to read, and edit."""
        return render(request, "memory.html", {**memory_view(), "editing": False})

    @app.get("/fragments/memory", response_class=HTMLResponse)
    async def memory_fragment(  # pyright: ignore[reportUnusedFunction]
        request: Request, v: str = "", edit: bool = False
    ) -> Response:
        """The memory as it is now, polled while read, so a change of the
        agent's shows (nothing while unchanged since version `v`); or, with
        `edit`, the box to edit it in."""
        context = memory_view()
        if not edit and v and v == context["m"]["version"]:
            return Response(status_code=204)
        return render(request, "_memory.html", {**context, "editing": edit})

    @app.post("/usher/memory", dependencies=htmx, response_class=HTMLResponse)
    async def memory_save(  # pyright: ignore[reportUnusedFunction]
        request: Request, text: Annotated[str, Form()] = "", base: Annotated[str, Form()] = ""
    ) -> HTMLResponse:
        """Save the memory as the user edited it, from version `base`: one
        the agent changed meanwhile is refused, and the text stays in the box."""
        try:
            usher.set_memory(text, base or None)
        except HubError as e:
            context = {**memory_view(), "editing": True, "error": str(e), "draft": text}
            return render(request, "_memory.html", context)
        return render(request, "_memory.html", {**memory_view(), "editing": False})

    @app.get("/usher/images/{image_id}")
    async def usher_image(image_id: int) -> Response:  # pyright: ignore[reportUnusedFunction]
        """An image posted in the chat. Only the four types the page sends,
        none of which runs a script; it never changes, so it is cached."""
        found = hub.store.chat_image(image_id)
        if found is None or found.media_type not in IMAGE_TYPES:
            raise HTTPException(status_code=404)
        headers = {
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=31536000, immutable",
            "Content-Security-Policy": views.MEDIA_POLICY,
        }
        return Response(found.data, media_type=found.media_type, headers=headers)

    @app.post("/usher/proposals/{row_id}", dependencies=htmx, response_class=HTMLResponse)
    async def usher_accept(  # pyright: ignore[reportUnusedFunction]
        request: Request, row_id: int, text: Annotated[str, Form()] = ""
    ) -> HTMLResponse:
        """Do what a proposal says, as the user edited it: its text, and the
        images they left in it (its form's `image` fields). A new or finished
        task reloads the page, so the rows show it."""
        fields = (await request.form()).getlist("image")
        kept = [int(f) for f in fields if isinstance(f, str) and f.isdigit()]
        try:
            await usher.accept(row_id, text, kept)
        except HubError as e:
            row = hub.store.chat_row(row_id)
            if row is None:
                raise HTTPException(status_code=404) from None
            context = {"m": row, "error": str(e), "draft": text or None, "kept": kept}
            return render(request, "_proposal.html", context)
        row = hub.store.chat_row(row_id)
        response = render(request, "_proposal.html", {"m": row, "error": None, "draft": None})
        if row is not None and row.payload.get("kind") in ("task", "finish"):
            response.headers["HX-Refresh"] = "true"
        return response

    @app.post("/usher/waiting/{row_id}/cancel", dependencies=htmx, response_class=HTMLResponse)
    async def usher_unsend(request: Request, row_id: int) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """Take back a message that waits for the agent's answer before it."""
        try:
            usher.cancel_waiting(row_id)
        except HubError as e:
            return usher_log(request, str(e))
        return usher_log(request)

    # The usher agent's timers

    def timers_context(request: Request) -> dict[str, Any]:
        """The bar's word on timers that fired: the latest, and how many
        more, until each is dismissed; before them, the focus block that
        ended; and a version of it, so a poll that would change nothing is
        answered with nothing. During a block, a reminder of yours shows at
        its time; what a timer woke the usher agent for waits for its end.

        On a card or session page the bar's own word on the focus comes with
        it (`block_oob`), so it ends there too, with nothing else redrawn."""
        focus = hub.focus()
        notices = [t for t in hub.store.timer_notices() if focus is None or not t.wake]
        over = hub.block_over()
        version = _version(
            (
                [(t.id, t.notice, t.notice_at) for t in notices],
                (over.until, len(over.cards)) if over is not None else None,
                (focus.project, focus.until) if focus is not None else None,
            )
        )
        path = urlsplit(request.headers.get("hx-current-url", "")).path
        name = following(request)
        card_page = path == "/" or path.endswith("/card") or name in hub.names
        return {
            "t": {"notices": notices, "over": over, "version": version},
            "focus": focus,
            "block_oob": card_page,
            "can_focus": card_page,
        }

    @app.get("/fragments/timers", response_class=HTMLResponse)
    async def timers_fragment(request: Request, v: str = "") -> Response:  # pyright: ignore[reportUnusedFunction]
        """Polled from the bar on every page; nothing (204) while unchanged."""
        context = timers_context(request)
        if v == context["t"]["version"]:
            return Response(status_code=204)
        return render(request, "_timers.html", context)

    @app.post("/timers/{timer_id}/seen", dependencies=htmx, response_class=HTMLResponse)
    async def timer_seen(request: Request, timer_id: int) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """ "ok" on a timer's firing in the bar: put it away."""
        usher.dismiss_notice(timer_id)
        return render(request, "_timers.html", timers_context(request))

    @app.post("/timers/{timer_id}/cancel", dependencies=htmx, response_class=HTMLResponse)
    async def timer_cancel(request: Request, timer_id: int) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """Cancel a timer from the overview's list of them, which comes back
        without it. One cancelled or fired meanwhile is gone from it already."""
        with contextlib.suppress(HubError):
            usher.cancel_timer(timer_id)
        return render(request, "_where.html", overview_context())

    @app.post("/usher/proposals/{row_id}/dismiss", dependencies=htmx, response_class=HTMLResponse)
    async def usher_dismiss(request: Request, row_id: int) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        with contextlib.suppress(HubError):  # dealt with already: show it as it is
            usher.dismiss(row_id)
        row = hub.store.chat_row(row_id)
        if row is None:
            raise HTTPException(status_code=404)
        return render(request, "_proposal.html", {"m": row, "error": None, "draft": None})

    @app.post("/projects/{name}/instruct", dependencies=htmx, response_class=HTMLResponse)
    async def instruct(  # pyright: ignore[reportUnusedFunction]
        request: Request, name: str, text: Annotated[str, Form()] = ""
    ) -> HTMLResponse:
        project = _project_or_404(hub, name)
        try:
            held = hub.send(name, text, await read_images(request))
        except (HubError, CardError) as e:
            return unsent(instruct_form(request, project, {"error": str(e), "draft": text}))
        note = "Queued: it goes when its turn ends." if held else "Sent."
        if held and following(request) == name:
            hub.used_offer(name, "queue")
        return instruct_form(request, project, {"note": note})

    @app.post("/projects/{name}/stop", dependencies=htmx, response_class=HTMLResponse)
    async def stop(name: str) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """Stop: the session's turn ends where it is, and its background
        work stops too (Hub.stop). Its card comes when the stopped turn
        ends, which the page's poll shows; a refusal says why beside the
        button."""
        _project_or_404(hub, name)
        try:
            await hub.stop(name)
        except HubError as e:
            return HTMLResponse(f'<span class="error">{escape(str(e))}</span>')
        return HTMLResponse('<span class="note">Stopping…</span>')

    @app.post("/projects/{name}/restart", dependencies=htmx, response_class=HTMLResponse)
    async def restart_session(name: str) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """ "restart" on a row, once you said yes: a new `claude` for the
        session, resuming its conversation, with Usher's current prompt and
        its project's model (Hub.restart); only while it is idle. A refusal
        says why beside the button."""
        _project_or_404(hub, name)
        try:
            said = await hub.restart(name)
        except HubError as e:
            return HTMLResponse(f'<span class="error">{escape(str(e))}</span>')
        return HTMLResponse(f'<span class="note">{escape(said)}</span>')

    @app.post("/held/{held_id}/take-back", dependencies=htmx, response_class=HTMLResponse)
    async def take_back(request: Request, held_id: int) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """Take a queued message back into its row's box, to change or drop."""
        found = hub.store.queued_message(held_id)
        if found is None:
            raise HTTPException(status_code=404)
        project = _project_or_404(hub, found.project)
        try:
            q = hub.take_back(held_id)
        except HubError as e:
            return instruct_form(request, project, {"error": str(e)})
        n = len(q.images)
        note = "Taken back: change it and send it again, or leave it."
        if n:
            note += f" Its {n} image{'' if n == 1 else 's'} did not come back: paste again."
        return instruct_form(request, project, {"note": note, "draft": q.text})

    @app.post("/projects/{name}/may-send/revoke", dependencies=htmx, response_class=HTMLResponse)
    async def revoke_send(name: str) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """Take back a row's "usher may send", from its tag. The rows come
        back as the overview's poll brings them, each mark that went gone."""
        _project_or_404(hub, name)
        try:
            hub.revoke_send(name)
        except HubError as e:  # taken back already, or usher.toml would not change
            log.warning("could not take back usher may send from %s: %s", name, e)
        html, version = overview_status(overview_context())
        return HTMLResponse(html + poller_html(version))

    @app.post("/projects/{name}/send-held", dependencies=htmx, response_class=HTMLResponse)
    async def send_held(request: Request, name: str) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """Send what is queued for a session that is not working any more."""
        project = _project_or_404(hub, name)
        try:
            hub.send_held(name)
        except HubError as e:
            return instruct_form(request, project, {"error": str(e)})
        return instruct_form(request, project, {"note": "Sent."})

    @app.post("/projects/{name}/tasks", dependencies=htmx, response_class=HTMLResponse)
    async def new_task(  # pyright: ignore[reportUnusedFunction]
        request: Request, name: str, text: Annotated[str, Form()] = ""
    ) -> HTMLResponse:
        """Start the instruction as a task in a new worktree of the project's
        repo. The overview reloads, so the task's row appears; a session's page
        stays, and says so."""
        project = _project_or_404(hub, name)
        try:
            task = await hub.start_task(name, text, await read_images(request))
        except (HubError, CardError) as e:
            return instruct_form(request, project, {"error": str(e), "draft": text})
        response = instruct_form(request, project, {"note": f"Started {task}."})
        if following(request) == name:
            hub.used_offer(name, "task")
        else:
            response.headers["HX-Refresh"] = "true"
        return response

    @app.post("/repos", dependencies=htmx, response_class=HTMLResponse)
    async def add_repo(  # pyright: ignore[reportUnusedFunction]
        request: Request,
        path: Annotated[str, Form()] = "",
        name: Annotated[str, Form()] = "",
    ) -> HTMLResponse:
        """ "Add a repo", under the overview's rows: the repo goes into
        usher.toml and onto the overview, and the page reloads to show its
        row. A refusal comes back in the form, with what was typed."""
        try:
            added = await hub.add_repo(path, name)
        except HubError as e:
            context = {"error": str(e), "path": path, "name": name, "open": True}
            return render(request, "_add_repo.html", context)
        response = render(request, "_add_repo.html", {"note": f"Added {added}."})
        response.headers["HX-Refresh"] = "true"
        return response

    @app.post("/projects/{name}/finish", dependencies=htmx, response_class=HTMLResponse)
    async def finish(name: str) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """Remove a task whose work is merged: its session, worktree and branch."""
        _project_or_404(hub, name)
        try:
            await hub.finish_task(name)
        except HubError as e:
            return HTMLResponse(f'<span class="error">{escape(str(e))}</span>')
        return HTMLResponse("", headers={"HX-Refresh": "true"})

    @app.post("/projects/{name}/weight", dependencies=htmx, response_class=HTMLResponse)
    async def weight(  # pyright: ignore[reportUnusedFunction]
        request: Request, name: str, weight: Annotated[str, Form()] = ""
    ) -> HTMLResponse:
        _project_or_404(hub, name)
        try:
            hub.set_weight(name, int(weight))
        except ValueError:
            p = hub.project(name)
            return render(request, "_weight.html", {"p": p, "error": "Whole numbers only."})
        return render(request, "_weight.html", {"p": hub.project(name), "note": "Saved."})

    @app.post("/projects/{name}/takeover", dependencies=htmx, response_class=HTMLResponse)
    async def takeover(name: str) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """Open the session in Ghostty on this machine, for the card's take-over link."""
        p = _project_or_404(hub, name)
        if not p.session_id:
            return HTMLResponse('<span class="error">No session to take over yet.</span>')
        if p.state is RunState.WORKING:
            # A second CLI on the session while the hub's is mid-turn, or while
            # its background work runs, would split the conversation.
            message = f"{p.name} is working. Take it over when its card comes."
            return HTMLResponse(f'<span class="error">{escape(message)}</span>')
        failed = await views.open_in_ghostty(p.path, p.session_id)
        if failed:
            return HTMLResponse(f'<span class="error">{escape(failed)}</span>')
        return HTMLResponse('<span class="note">Opened in Ghostty.</span>')

    # The raw things every card links to

    @app.get("/cards", response_class=HTMLResponse)
    async def old_cards(request: Request) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """Every card no longer waiting, the latest first, each opening its
        session's page at the turn it came from."""
        cards = hub.store.old_cards()
        repos: dict[str, str] = {}
        for name in {c.project for c in cards}:
            p = hub.store.project(name)
            repos[name] = (p.repo if p else None) or name
        found = views.old_cards(cards, repos, hub.store.titles())
        return render(request, "cards.html", {"cards": found})

    def rules_context(repo: str, notice: str = "", error: str = "") -> dict[str, Any]:
        asks = views.allowed_asks(hub.store.events_of("permission_allowed_by_rule"), repo)
        return {
            "repo": repo,
            "p": hub.store.project(repo),  # the bar's
            "uses": views.rule_uses(hub.rules_for(repo), asks),
            "asks": asks[-RECENT_ALLOWED:][::-1],
            "allowed": len(asks),
            "notice": notice,
            "error": error,
        }

    @app.get("/projects/{name}/rules", response_class=HTMLResponse)
    async def rules_page(request: Request, name: str) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """What a repo's sessions, its tasks' included, may do without a card
        (rules.py): each rule with the requests it allowed, to remove one,
        and the latest of those requests. A task's address shows its repo's."""
        _stored_or_404(hub, name)
        return render(request, "rules.html", rules_context(hub.repo_of(name)))

    @app.post(
        "/projects/{name}/rules/{rule_id}/remove", dependencies=htmx, response_class=HTMLResponse
    )
    async def remove_rule(request: Request, name: str, rule_id: int) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """Stop keeping a rule: the repo's sessions are asked again."""
        _stored_or_404(hub, name)
        repo = hub.repo_of(name)
        row = hub.store.rule(rule_id)
        if row is None or row.repo != repo:
            return render(request, "_rules.html", rules_context(repo, error="That rule is gone."))
        hub.remove_rule(rule_id)
        notice = f"Removed {row.rule}: {repo}'s sessions are asked for it again."
        return render(request, "_rules.html", rules_context(repo, notice=notice))

    @app.get("/tokens", response_class=HTMLResponse)
    async def tokens_page(request: Request) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """Where the tokens went, every Claude Code session on this machine
        (tokens.py): the transcripts are read in a worker thread, on from
        where they were read last."""
        sessions = await asyncio.to_thread(token_index.sessions)
        projects = hub.store.projects()
        spent = tokens.report(sessions, projects, hub.store.session_ids(), USHERS_OWN)
        recent, week = tokens.Tokens(), tokens.Tokens()
        for s in spent:
            recent.add(s.recent)
            week.add(s.week)
        context = {
            "spent": spent,
            "titles": {p.name: p.title for p in projects if p.title},
            "live": {p.name for p in hub.projects()},
            "recent": recent,
            "week": week,
            "share": tokens.share,
        }
        return render(request, "tokens.html", context)

    @app.get("/projects/{name}/file", response_class=HTMLResponse)
    async def project_file(request: Request, name: str, path: str = "") -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """One project file on a page of its own, as a card's column shows it.
        Only files inside the project."""
        p = _project_or_404(hub, name)
        found = views.project_file(path, p.path)
        if found is None:
            raise HTTPException(status_code=404)
        artifact = await asyncio.to_thread(views.read_artifact, found, p.path, "", p.name)
        return render(request, "file.html", {"p": p, "a": artifact})

    @app.get("/projects/{name}/media")
    async def project_media(name: str, path: str = "") -> FileResponse:  # pyright: ignore[reportUnusedFunction]
        """A sound or an image in the project, for the column beside a card
        or the file's page. Byte ranges are served, as Safari needs to play a
        sound. Only sounds and images: any other file served from here could
        run on the hub's pages, and an SVG's script is stopped by its policy."""
        p = _project_or_404(hub, name)
        found = views.project_file(path, p.path)
        kind = views.media_type(found) if found else None
        if found is None or kind is None:
            raise HTTPException(status_code=404)
        headers = {
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-cache",
            "Content-Security-Policy": views.MEDIA_POLICY,
        }
        return FileResponse(found, media_type=kind, headers=headers)

    async def place_of(name: str, at: str) -> tuple[ProjectRow, views.Place]:
        """Which checkout of a project's repo to look at: the one `at` names,
        else where its session last edited a file, else its own. A session in
        a repo's main checkout may well do its work in another worktree."""
        p = _project_or_404(hub, name)
        checkouts = await git.worktrees(p.path)
        entries = await read_transcript(p) if len(checkouts) > 1 else []
        place = views.place_for_changes(p.path, checkouts, entries, at)
        if place is None:
            raise HTTPException(status_code=404)
        return p, place

    def home_of(p: ProjectRow) -> Path:
        """The checkout a project's work came from, and is merged back into: a
        task's repo's, or the project's own."""
        repo = hub.store.project(p.repo) if p.repo else None
        return repo.path if repo is not None else p.path

    async def target_of(name: str, at: str) -> tuple[ProjectRow, views.Place, push.Target | None]:
        """A checkout of a project's repo, as for the changes, and where its
        branch goes."""
        p, place = await place_of(name, at)
        return p, place, await push.target(place.at, home_of(p))

    def at_work(p: ProjectRow, *paths: Path) -> str | None:
        """Why git should not touch `paths` now: `p` is at work, or a session
        runs in one of them and is. A merge under a working session could take
        half of what it is committing."""
        places = {path.resolve() for path in paths}
        for name in hub.names:
            q = hub.project(name)
            working = hub.is_working(name) or q.state is RunState.WORKING
            if working and (name == p.name or q.path.resolve() in places):
                return f"{name} is working. Try again when its card comes."
        return None

    async def changes_context(
        name: str, at: str, file: str = "", since: str = ""
    ) -> dict[str, Any]:
        """The branch's changes, or with `since` "last" those since your last
        message, where its files were kept then (`has_last`): in the
        project's own checkout alone."""
        p, place, t = await target_of(name, at)
        kept = await git.kept_snapshot(place.at, p.name) if place.at == place.own else None
        if since == "last" and kept is not None:
            d = await views.diff_since(place.at, kept, only=file)
        else:
            d = await views.git_diff(place.at, only=file)
        return {"p": p, "place": place, "t": t, "d": d, "has_last": kept is not None}

    def beside(text: str, error: bool = False) -> HTMLResponse:
        """A note or an error to show beside a button."""
        return HTMLResponse(f'<span class="{"error" if error else "note"}">{escape(text)}</span>')

    @app.post("/projects/{name}/merge", dependencies=htmx, response_class=HTMLResponse)
    async def merge(name: str, at: str = "") -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """Merge the branch the changes show into the one it came from and
        push that; or, on that branch itself, bring it up to date and push it."""
        p, place, t = await target_of(name, at)
        if t is None:
            return beside("There is no branch here to merge or push.", error=True)
        busy = at_work(p, place.at, t.checkout)
        if busy:
            return beside(busy, error=True)
        try:
            async with doing(f"merge in {name}"):
                done = await push.merge_and_push(t, place.at)
        except push.PushError as e:
            hub.store.log(
                name,
                "merge_failed",
                {"branch": t.branch, "into": t.into, "said": str(e)},
                hub.clock(),
            )
            return beside(str(e), error=True)
        hub.store.log(
            name, "merged", {"branch": t.branch, "into": t.into, "said": done}, hub.clock()
        )
        return beside(done)

    def kept_drafts() -> dict[str, Any]:
        found = hub.store.setting(DRAFTS)
        return cast("dict[str, Any]", found) if isinstance(found, dict) else {}

    async def draft_pr(p: ProjectRow, at: Path, t: push.Target, fresh: bool) -> push.Draft:
        """A pull request's draft for the branch's head, kept in the database,
        so opening its tab again, even after a restart, does not ask the model
        again. Your edits stay in the page."""
        _, head = await git.run(at, "rev-parse", t.branch)
        key = f"{at}@{head.strip()}"
        kept = kept_drafts().get(key)
        if not fresh and isinstance(kept, dict):
            found = cast("dict[str, Any]", kept)
            return push.Draft(str(found.get("title", "")), str(found.get("body", "")))
        entries = await read_transcript(p)
        asked = [e.text for e in entries if isinstance(e, views.Said) and e.role == "user"]
        request = await push.draft_request(t, at, asked)
        draft = push.parse_draft(await hub.agent.one_off(request, push.DRAFT_SYSTEM, p.model))
        drafts = {k: v for k, v in kept_drafts().items() if k != key}
        drafts[key] = {"title": draft.title, "body": draft.body}
        hub.store.set_setting(DRAFTS, dict(list(drafts.items())[-DRAFTS_KEPT:]))
        return draft

    def pr_tab(request: Request, context: dict[str, Any]) -> HTMLResponse:
        return render(request, "_pr.html", context)

    @app.get("/projects/{name}/pr", response_class=HTMLResponse)
    async def pull_request(  # pyright: ignore[reportUnusedFunction]
        request: Request, name: str, at: str = "", fresh: str = ""
    ) -> HTMLResponse:
        """The pull request tab beside a card: the branch's pull request, or a
        draft of one to edit and create. `fresh` drafts it again."""
        p, place, t = await target_of(name, at)
        context: dict[str, Any] = {"p": p, "place": place, "t": t}
        if t is None or not t.merges or t.upstream is None:
            return pr_tab(request, context)
        try:
            found = await push.find_pr(place.at, t.branch)
        except push.PushError as e:
            return pr_tab(request, {**context, "error": str(e)})
        if found is not None and found.state != "CLOSED":
            return pr_tab(request, {**context, "pr": found})
        context["closed"] = found
        if not await push.ahead(t, place.at):
            return pr_tab(request, {**context, "empty": True})
        try:
            draft = await draft_pr(p, place.at, t, fresh=bool(fresh))
        except Exception as e:
            log.exception("%s: could not draft a pull request", name)
            error = f"Claude could not draft it ({e}). Write it here instead."
            return pr_tab(request, {**context, "draft": push.Draft("", ""), "error": error})
        return pr_tab(request, {**context, "draft": draft, "drafted": True})

    @app.post("/projects/{name}/pr", dependencies=htmx, response_class=HTMLResponse)
    async def create_pull_request(  # pyright: ignore[reportUnusedFunction]
        request: Request,
        name: str,
        at: str = "",
        title: Annotated[str, Form()] = "",
        body: Annotated[str, Form()] = "",
    ) -> HTMLResponse:
        """Push the branch and create its pull request from the edited draft.
        If it fails, the draft comes back as it was sent, with why."""
        p, place, t = await target_of(name, at)
        draft = push.Draft(title, body)
        context: dict[str, Any] = {"p": p, "place": place, "t": t, "draft": draft}
        if t is None or not t.merges or t.upstream is None:
            return pr_tab(request, context)
        busy = at_work(p, place.at)
        if busy:
            return pr_tab(request, {**context, "error": busy})
        try:
            async with doing(f"pull request in {name}"):
                made = await push.create_pr(t, place.at, draft)
        except push.PushError as e:
            return pr_tab(request, {**context, "error": str(e)})
        hub.store.log(name, "pr_created", {"branch": t.branch, "url": made.url}, hub.clock())
        return pr_tab(request, {**context, "pr": made, "created": True})

    @app.post("/projects/{name}/pr/push", dependencies=htmx, response_class=HTMLResponse)
    async def push_pr_branch(name: str, at: str = "") -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """Push an open pull request's branch, for the commits made since."""
        p, place, t = await target_of(name, at)
        if t is None or not t.merges or t.upstream is None:
            return beside("There is no branch here to push.", error=True)
        busy = at_work(p, place.at)
        if busy:
            return beside(busy, error=True)
        try:
            async with doing(f"push in {name}"):
                return beside(await push.push_branch(t, place.at))
        except push.PushError as e:
            return beside(str(e), error=True)

    @app.post("/projects/{name}/gitgui", dependencies=htmx, response_class=HTMLResponse)
    async def git_gui(name: str, at: str = "") -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """Open git gui on this machine, on the checkout the changes show."""
        _, place = await place_of(name, at)
        failed = await views.open_git_gui(place.at)
        if failed:
            return HTMLResponse(f'<span class="error">{escape(failed)}</span>')
        where = escape(views.home_path(place.at))
        return HTMLResponse(f'<span class="note">Opened git gui on {where}.</span>')

    @app.get("/projects/{name}/diff", response_class=HTMLResponse)
    async def diff(  # pyright: ignore[reportUnusedFunction]
        request: Request, name: str, at: str = "", file: str = "", since: str = ""
    ) -> HTMLResponse:
        """The changes on a page of their own, or with `file`, that file's whole diff."""
        return render(request, "diff.html", await changes_context(name, at, file, since))

    @app.get("/projects/{name}/changes", response_class=HTMLResponse)
    async def changes(  # pyright: ignore[reportUnusedFunction]
        request: Request, name: str, at: str = "", since: str = ""
    ) -> HTMLResponse:
        """The Changes tab beside a card, or a session at work: the diff page's
        content, read only when the tab is opened, so showing a card runs no git."""
        if following(request) == name and session_card(name) is None:
            hub.used_offer(name, "changes")
        return render(request, "changes.html", await changes_context(name, at, since=since))

    return app


def _stored_or_404(hub: Hub, name: str) -> ProjectRow:
    """A project or task the database knows, finished or not, as a session's
    page shows it; `_project_or_404` is for the hub's own."""
    p = hub.store.project(name)
    if p is None:
        raise HTTPException(status_code=404)
    return p


def _version(value: object) -> str:
    """A short fingerprint of what a poll would send, so one that would
    change nothing is answered with nothing."""
    return hashlib.sha1(repr(value).encode()).hexdigest()[:12]


def _project_or_404(hub: Hub, name: str) -> ProjectRow:
    try:
        return hub.project(name)
    except HubError:
        raise HTTPException(status_code=404) from None
