"""The two pages, their polled fragments and the actions behind their buttons."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, cast
from urllib.parse import quote

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import escape
from starlette.datastructures import UploadFile
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from usher import git, push, views
from usher.agent import IMAGE_COUNT_LIMIT, IMAGE_LIMIT, IMAGE_TYPES, Image, images_note
from usher.cards import Action, CardError, CardState, Kind, RunState, Status, actions_for
from usher.db import CardRow, ProjectRow
from usher.hub import LOST, SNOOZES, Hub, HubError
from usher.update import NEW_LIMIT, Updates
from usher.usher_agent import Brain, ChatImage, Tool, UsherAgent, link, started_task

log = logging.getLogger("usher.web")
HERE = Path(__file__).parent
LOCAL_HOSTS = ("127.0.0.1", "localhost")

# Actions a page may post. Supersede is the hub's own.
BUTTON_ACTIONS = {a for kind in Kind for a in actions_for(kind)}
# The setting that keeps pull requests' drafts, and how many it keeps.
DRAFTS = "pr_drafts"
DRAFTS_KEPT = 20
# The hub's commit, on every response; and the page's, on every request htmx
# makes, so the bar knows a page is older than the hub (base.html).
COMMIT_HEADER = "X-Usher-Commit"
PAGE_HEADER = "X-Usher-Page"


def htmx_only(request: Request) -> None:
    """Refuse a POST that htmx did not send. A form on another site can post to
    localhost but cannot add this header, and these POSTs can run commands."""
    if request.headers.get("hx-request") != "true":
        raise HTTPException(status_code=403, detail="Usher accepts actions from its own pages only")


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
) -> FastAPI:
    updates = updates or Updates(commit=None)
    usher = UsherAgent(hub, brain or NoBrain(), usher_repo, updates, hub_log)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        await hub.reattach()  # the sessions that ran on while no hub was up
        hub.clear_closed_work()
        hub.backfill_titles()
        usher.recover()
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
    templates.env.filters["day"] = views.day
    templates.env.filters["home"] = views.home_path
    filters = cast("dict[str, Any]", templates.env.filters)  # for those typeshed's union lacks
    filters["clip"] = views.clip  # see globals below
    filters["checked_out"] = git.checked_out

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
        # A task the usher agent's chat says was started, linked (_chat.html).
        started_task=started_task,
        task_link=link,
        project_row=hub.store.project,
        # The commit this hub runs, which each page notes (base.html).
        updates=updates,
    )
    htmx = [Depends(htmx_only)]

    def render(request: Request, name: str, context: dict[str, Any]) -> HTMLResponse:
        return templates.TemplateResponse(request, name, context)

    def focus_swap(request: Request, context: dict[str, Any]) -> HTMLResponse:
        """The focus fragment that replaces the card on screen, and the bar over
        it, swapped out of band. On the card page the address goes back to /,
        so a reload after /projects/<name>/card shows the next card; on a
        session's page it stays the session's."""
        response = render(request, "_focus.html", {**context, "oob": True})
        session = context.get("session")
        response.headers["HX-Replace-Url"] = session_url(session) if session else "/"
        return response

    def session_url(name: str) -> str:
        return f"/projects/{quote(name, safe='')}"

    def session_card(name: str) -> CardRow | None:
        """The card a session's page shows: its next in the queue, else any
        of its cards still open, since on its own page one set aside or held
        back is still its latest word. None for a finished task."""
        if name not in hub.names:
            return None
        return hub.card_for(name) or next(iter(hub.store.open_cards(name)), None)

    async def following(request: Request) -> str | None:
        """The session whose page an action came from, which each request
        from it names (`session`), so the answer stays on that session. None
        from the card page, whose answer is the queue's next card."""
        name = (await request.form()).get("session")
        if isinstance(name, str) and name and hub.store.project(name) is not None:
            return name
        return None

    async def moved_on(
        request: Request, session: str | None, done: CardRow | None = None, **extra: Any
    ) -> HTMLResponse:
        """What shows once the card on screen is dealt with: on a session's
        page, the session, at work on what you said or with its next card; on
        the card page, the next card in the queue."""
        if session is not None:
            context = await card_context(session_card(session), session=session, **extra)
        else:
            context = await card_context(next_after(done) if done else hub.next_card(), **extra)
        return focus_swap(request, context)

    async def read_transcript(project: ProjectRow) -> list[views.Entry]:
        """The project's conversation, or none if it cannot be read: a card or
        page without it is better than no card at all."""
        if not project.session_id:
            return []
        try:
            return await asyncio.to_thread(views.transcript, project.session_id, project.path)
        except Exception:
            log.exception("%s: could not read the transcript", project.name)
            return []

    def waiting_context() -> dict[str, Any]:
        """What the card page says about the queue: the focus, the cards set
        aside with "not now", and those the focus holds back."""
        focus = hub.focus()
        focused = None
        if focus is not None:
            focused = next((r for r in hub.overview() if r.project.name == focus.project), None)
        return {
            "focus": focus,
            "focused": focused,
            "parked": hub.parked(),
            "held": sum(1 for a in hub.aside() if a.why == "held"),
            "snoozes": SNOOZES,
        }

    def session_status(p: ProjectRow) -> str:
        """What a session's page says under its latest turn when no card is
        on screen: whether it works on, and how."""
        if p.name not in hub.names:
            return "finished"
        if p.state is RunState.WORKING:
            # Its turn ended, but background work it started runs on.
            return "background" if p.progress is not None else "working"
        if p.state is RunState.ERROR:
            return "error"
        # A task whose card was closed, off the overview (Hub.overview).
        return "closed" if p.repo is not None and p.last_instruction is None else "idle"

    def live_part(
        p: ProjectRow, turns: list[views.Turn], at: int, card: CardRow | None
    ) -> dict[str, Any]:
        """The live end of a session's page (_live.html): the turns that
        ended since turn `at`, which join the ones over them, then the latest
        turn, which the page asks for again every second, and what the
        session is doing, unless a card on screen says it. Its version lets an
        unchanged one be answered with nothing: a turn only grows, by an entry
        or a tool's result, so counting those is enough."""
        last = max(len(turns) - 1, 0)
        at = min(max(at, 0), last)
        status = "" if card is not None else session_status(p)
        latest = turns[last] if turns else None
        steps = latest.steps if latest else []
        seen = (
            last,
            latest.asked.text if latest and latest.asked else None,
            [
                (e.kind, e.result is None) if isinstance(e, views.ToolCall) else e.text
                for e in steps
            ],
            status,
            p.progress,
        )
        return {
            "done": turns[at:last],
            "done_at": at,
            "live_at": last,
            "live_turn": latest,
            "status": status,
            "live_version": hashlib.sha1(repr(seen).encode()).hexdigest()[:12],
        }

    async def card_context(
        card: CardRow | None, session: str | None = None, old: CardRow | None = None, **extra: Any
    ) -> dict[str, Any]:
        """What a session's page shows: its conversation, kept up to date
        while it works, and its card, if one is on screen. `card` alone is
        the card page's (session None): one card at a time, from the queue.
        With `session`, a session's own page, with or without a card; `old`,
        a card it raised long ago, marks the turn it came from."""
        # `card_page`: the bar over the page is the card page's (see _bar.html).
        context: dict[str, Any] = {
            "card": card,
            "card_page": True,
            "session": session,
            **waiting_context(),
            **extra,
        }
        name = card.project if card is not None else session
        if name is None:
            return context
        project = hub.store.project(name)
        assert project is not None
        context.update(
            project=project,
            more=sum(1 for c in hub.queue() if card is None or c.id != card.id),
            takeover=views.takeover_command(project.path, project.session_id),
            # A message the session never got: not a turn it finished, and
            # the transcript's last message, before it, is not what you said.
            lost=card is not None and card.kind is Kind.REPLY and LOST in card.body,
        )
        reply = card.body if card is not None and card.kind is Kind.REPLY else ""
        turns = views.session_turns(await read_transcript(project), reply)
        marked = views.card_turn(turns, old.body) if old is not None else None
        talk = views.conversation(turns, start=marked)
        context.update(talk=talk, marked=marked, **live_part(project, turns, talk.last, card))
        if card is None:
            return context
        if card.kind is Kind.REPLY:
            # Project files the reply links to, shown in a column beside it.
            files = await asyncio.to_thread(
                views.read_artifacts, card.body, project.path, project.name
            )
            context.update(artifacts=files)
        if card.kind is Kind.PERMISSION:
            context.update(perm=views.permission_view(card.body), live=hub.is_waiting_for(card.id))
        return context

    def overview_context() -> dict[str, Any]:
        """What the overview's rows and its line of where things stand show:
        the cards the focus holds back, and those set aside."""
        rows = hub.overview()
        counts = {s: sum(1 for r in rows if r.status is s) for s in Status}
        return {
            "rows": rows,
            "counts": counts,
            "held": sum(1 for r in rows for a in r.aside if a.why == "held"),
            # The repos in usher.toml's order, for grouping the rows by repo.
            "repo_order": {name: i for i, name in enumerate(hub.names)},
            "focus": hub.focus(),
            "parked": hub.parked(),
        }

    def usher_view() -> dict[str, Any]:
        return {"rows": usher.rows(), "busy": usher.busy, "version": usher.version()}

    def usher_log(request: Request, error: str | None = None) -> HTMLResponse:
        response = render(request, "_usher_log.html", {"usher": usher_view(), "error": error})
        if error:  # the message stays in its box (_usher.html)
            response.headers["X-Usher-Refused"] = "true"
        return response

    def usher_said(asked: int) -> dict[str, Any]:
        """The card page's line under its box to the usher agent: the
        answer to the message sent from it, one line until opened."""
        rows = usher.answer(asked)
        said = [r for r in rows if r.role in ("usher", "note")]
        reply = said[-1] if said else None
        line = views.first_line(reply.text) if reply else ""
        question = hub.store.chat_row(asked)
        return {
            "asked": asked,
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
            "busy": reply is None and usher.busy,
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
        return html, hashlib.sha1(html.encode()).hexdigest()[:12]

    def poller(version: str) -> str:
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
        u["version"] = hashlib.sha1(repr(sorted(u.items())).encode()).hexdigest()[:12]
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
        updates.request(lambda: hub.quiet() and not usher.busy)
        return render(request, "_update.html", await update_context(request))

    # Focus

    @app.get("/", response_class=HTMLResponse)
    async def focus(request: Request) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        return render(request, "focus.html", await card_context(hub.next_card()))

    @app.get("/projects/{name}/card", response_class=HTMLResponse)
    async def project_card(request: Request, name: str) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """One project's next card, linked from the overview. Answering it goes
        on to the next card in the whole queue, as on the focus page."""
        _project_or_404(hub, name)
        card = hub.card_for(name)
        if card is None:
            notice = f"{name} has no card waiting."
            return render(request, "focus.html", await card_context(hub.next_card(), notice=notice))
        return render(request, "focus.html", await card_context(card))

    @app.get("/projects/{name}", response_class=HTMLResponse)
    async def session_page(  # pyright: ignore[reportUnusedFunction]
        request: Request, name: str, card: int | None = None
    ) -> HTMLResponse:
        """A session's page: its conversation, which grows while it works,
        and its card in place once its turn ends. Answering the card stays
        here, to watch it work on what you said. With `card`, a card it
        raised long ago, as "old cards" links it, the page opens at the turn
        the card came from. A finished task's too. Where the overview's rows
        and the usher agent's links to a task go."""
        if hub.store.project(name) is None:
            raise HTTPException(status_code=404)
        old = hub.store.card(card) if card is not None else None
        if old is not None and old.project != name:
            old = None
        context = await card_context(session_card(name), session=name, old=old)
        return render(request, "focus.html", context)

    @app.get("/projects/{name}/transcript")
    async def transcript(name: str, card: int | None = None) -> RedirectResponse:  # pyright: ignore[reportUnusedFunction]
        """Where a session's transcript was, before its page showed it."""
        if hub.store.project(name) is None:
            raise HTTPException(status_code=404)
        query = f"?card={card}" if card is not None else ""
        return RedirectResponse(session_url(name) + query, status_code=303)

    @app.get("/fragments/live/{name}", response_class=HTMLResponse)
    async def live(  # pyright: ignore[reportUnusedFunction]
        request: Request, name: str, at: int = 0, card: str = "", v: str = ""
    ) -> Response:
        """The live end of a session's page, asked for every second: what
        the session did since turn `at`, the turn it is in, and what it is
        doing; nothing while none of it changed since version `v`. `card` is
        the card on the page, whose text the turn leaves out."""
        p = hub.store.project(name)
        if p is None:
            raise HTTPException(status_code=404)
        shown = hub.store.card(int(card)) if card.isdigit() else None
        if shown is not None and shown.project != name:
            shown = None
        reply = shown.body if shown is not None and shown.kind is Kind.REPLY else ""
        part = live_part(p, views.session_turns(await read_transcript(p), reply), at, shown)
        if v == part["live_version"]:
            return Response(status_code=204)
        return render(request, "_live.html", {"project": p, "card": shown, **part})

    @app.get("/fragments/turns/{name}", response_class=HTMLResponse)
    async def earlier_turns(request: Request, name: str, to: int = 0) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """A session's turns before turn `to`, which its page left out, for
        its "earlier turns"."""
        p = hub.store.project(name)
        if p is None:
            raise HTTPException(status_code=404)
        turns = views.turns(await read_transcript(p))[: max(to, 0)]
        return render(request, "_turns.html", {"project": p, "turns": turns})

    @app.get("/fragments/focus", response_class=HTMLResponse)
    async def focus_fragment(  # pyright: ignore[reportUnusedFunction]
        request: Request, shown: str = "", session: str = ""
    ) -> Response:
        """The next card, but only when the one on screen is done with: a card you
        are reading or typing into is never swapped away under you. One set
        aside with "not now", say by the usher agent you asked from the bar,
        is done with for now.

        On a session's page (`session`), its card, once one comes, and the
        session at work once the card on screen is done with. Its turn as it
        works comes by a poll of its own (`live`)."""
        current = hub.store.card(int(shown)) if shown.isdigit() else None
        if session:
            if hub.store.project(session) is None:
                raise HTTPException(status_code=404)
            if current is not None and current.state is CardState.OPEN:
                return Response(status_code=204)
            card = session_card(session)
            if current is None and card is None:
                return Response(status_code=204)
            return focus_swap(request, await card_context(card, session=session))
        set_aside = current is not None and any(c.id == current.id for c in hub.parked())
        if current is not None and current.state is CardState.OPEN and not set_aside:
            return Response(status_code=204)
        card = next_after(current)
        if card is None and not shown:
            return Response(status_code=204)
        return focus_swap(request, await card_context(card))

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
        from a session's page too, as the card is put off for the queue's.
        Registered before the route for the other actions, which would take it."""
        try:
            hub.snooze(card_id, minutes)
        except HubError as e:
            return await refused(request, card_id, str(e), await following(request))
        return await moved_on(request, None)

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
        return HTMLResponse(html + poller(version))

    async def refused(
        request: Request, card_id: int, error: str, session: str | None, **extra: Any
    ) -> HTMLResponse:
        """The card again with why its button did nothing, or, once it has
        moved on, what comes next with that said over it."""
        card = hub.store.card(card_id)
        if card is not None and card.state is CardState.OPEN:
            context = await card_context(card, session=session, error=error, **extra)
            return focus_swap(request, context)
        return await moved_on(request, session, card, notice=error)

    @app.post("/cards/{card_id}/merge-and-close", dependencies=htmx, response_class=HTMLResponse)
    async def merge_and_close(request: Request, card_id: int) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """A task card's "Merge and close": its session merges, and Usher
        checks the merge, then removes the task; a task merged already goes
        at once. On the task's page, the page stays to watch it merge.
        Registered before the route for the other buttons."""
        session = await following(request)
        try:
            finished = await hub.merge_and_close(card_id)
        except (HubError, CardError) as e:
            return await refused(request, card_id, str(e), session)
        card = hub.store.card(card_id)
        name = card.project if card else ""
        notice = (
            f"{name} was merged already, so it is finished: its worktree and branch are removed."
            if finished
            else f"{name} is merging. Usher removes the task once it has checked the merge."
        )
        return await moved_on(request, None if finished else session, notice=notice)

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
            return await refused(request, card_id, str(e), await following(request))
        branch = task.branch if task else ""
        notice = f"Discarded {card.project}: its worktree and its branch {branch} are deleted."
        if at:
            notice += (
                f" The branch was at {at[:10]}, which git keeps for a while if you want it back."
            )
        return await moved_on(request, None, notice=notice)  # nothing is left of it to show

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
        session = await following(request)
        sent: list[Image] = []
        try:
            sent = await read_images(request)
            hub.act(card_id, chosen, text, sent)
        except (HubError, CardError) as e:
            card = hub.store.card(card_id)
            if card is not None and card.state is CardState.OPEN:
                return await refused(request, card_id, str(e), session, draft=text)
            if dismiss:  # a dead permission card, dismissed on purpose: nothing to report
                return await moved_on(request, session, card)
            # The card moved on, for example answered from the overview. Give
            # back what was typed, since it went nowhere.
            said = " ".join(s for s in (text.strip(), images_note(len(sent))) if s)
            notice = f"{e} Your reply was not sent: {said}" if said else str(e)
            return await moved_on(request, session, card, notice=notice)
        # Skip puts the card behind the others, so the next of them shows,
        # from a session's page too.
        return await moved_on(request, None if chosen is Action.SKIP else session)

    @app.post("/focus", dependencies=htmx, response_class=HTMLResponse)
    async def stay(  # pyright: ignore[reportUnusedFunction]
        request: Request,
        project: Annotated[str, Form()],
        card: Annotated[str, Form()] = "",
    ) -> HTMLResponse:
        """ "Stay here": focus on the card's project; the card stays on screen."""
        _project_or_404(hub, project)
        hub.set_focus(project)
        return await still_shown(request, card)

    @app.post("/focus/leave", dependencies=htmx, response_class=HTMLResponse)
    async def leave(  # pyright: ignore[reportUnusedFunction]
        request: Request, card: Annotated[str, Form()] = ""
    ) -> HTMLResponse:
        """Leave the focus: every card is in the queue again."""
        hub.clear_focus()
        return await still_shown(request, card)

    async def still_shown(request: Request, card: str) -> HTMLResponse:
        """The page as it was, its bar redrawn: the card on screen while it
        is open, or what comes once it is not."""
        session = await following(request)
        shown = hub.store.card(int(card)) if card.isdigit() else None
        if shown is None or shown.state is not CardState.OPEN:
            return await moved_on(request, session)
        return focus_swap(request, await card_context(shown, session=session))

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
        return HTMLResponse(html + poller(version))

    @app.get("/fragments/log/{name}", response_class=HTMLResponse)
    async def row_log(request: Request, name: str, v: str = "") -> Response:  # pyright: ignore[reportUnusedFunction]
        """An open row's recent history, from its transcript: asked for when
        the row opens and every few seconds while it stays open, and nothing
        when it has not changed since version `v`, so a selection in it lasts."""
        p = _project_or_404(hub, name)
        lines = views.recent(views.turns(await read_transcript(p))) if p.session_id else []
        session = bool(p.session_id)
        version = hashlib.sha1(repr((lines, session)).encode()).hexdigest()[:12]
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
        return render(request, "_instruct.html", {"p": project, "busy": busy, **context})

    # The usher agent

    @app.get("/fragments/usher", response_class=HTMLResponse)
    async def usher_fragment(  # pyright: ignore[reportUnusedFunction]
        request: Request, v: str = "", asked: int | None = None
    ) -> Response:
        """The chat, when it changed since version `v`; with `asked`, the
        card page's line, with what followed that message."""
        if v == usher.version():
            return Response(status_code=204)
        if asked is not None:
            return render(request, "_usher_said.html", {"said": usher_said(asked)})
        return usher_log(request)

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
            hub.send(name, text, await read_images(request))
        except (HubError, CardError) as e:
            return instruct_form(request, project, {"error": str(e), "draft": text})
        return instruct_form(request, project, {"note": "Sent."})

    @app.post("/projects/{name}/tasks", dependencies=htmx, response_class=HTMLResponse)
    async def new_task(  # pyright: ignore[reportUnusedFunction]
        request: Request, name: str, text: Annotated[str, Form()] = ""
    ) -> HTMLResponse:
        """Start the instruction as a task in a new worktree of the project's
        repo. The page reloads, so the task's row appears."""
        project = _project_or_404(hub, name)
        try:
            task = await hub.start_task(name, text, await read_images(request))
        except (HubError, CardError) as e:
            return instruct_form(request, project, {"error": str(e), "draft": text})
        response = instruct_form(request, project, {"note": f"Started {task}."})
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

    async def changes_context(name: str, at: str, file: str = "") -> dict[str, Any]:
        p, place, t = await target_of(name, at)
        return {"p": p, "place": place, "t": t, "d": await views.git_diff(place.at, only=file)}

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
        request: Request, name: str, at: str = "", file: str = ""
    ) -> HTMLResponse:
        """The changes on a page of their own, or with `file`, that file's whole diff."""
        return render(request, "diff.html", await changes_context(name, at, file))

    @app.get("/projects/{name}/changes", response_class=HTMLResponse)
    async def changes(request: Request, name: str, at: str = "") -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """The Changes tab beside a card: the diff page's content, read only
        when the tab is opened, so showing a card runs no git."""
        return render(request, "changes.html", await changes_context(name, at))

    return app


def _project_or_404(hub: Hub, name: str) -> ProjectRow:
    try:
        return hub.project(name)
    except HubError:
        raise HTTPException(status_code=404) from None
