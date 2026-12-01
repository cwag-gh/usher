"""The two pages, their polled fragments and the actions behind their buttons."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import escape
from starlette.middleware.trustedhost import TrustedHostMiddleware

from usher import views
from usher.cards import Action, CardError, CardState, Kind, Status, actions_for
from usher.db import CardRow, ProjectRow
from usher.hub import Hub, HubError

HERE = Path(__file__).parent
LOCAL_HOSTS = ("127.0.0.1", "localhost")

# Actions a page may post. Supersede and expire are the hub's own.
BUTTON_ACTIONS = {a for kind in Kind for a in actions_for(kind)}


def htmx_only(request: Request) -> None:
    """Refuse a POST that htmx did not send. A form on another site can post to
    localhost but cannot add this header, and these POSTs can run commands."""
    if request.headers.get("hx-request") != "true":
        raise HTTPException(status_code=403, detail="Usher accepts actions from its own pages only")


def create_app(hub: Hub, allowed_hosts: Sequence[str] = LOCAL_HOSTS) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        yield
        await hub.shutdown()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(allowed_hosts))
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.filters["markdown"] = views.markdown
    templates.env.filters["ago"] = views.ago
    templates.env.filters["clock"] = views.clock
    htmx = [Depends(htmx_only)]

    def render(request: Request, name: str, context: dict[str, Any]) -> HTMLResponse:
        return templates.TemplateResponse(request, name, context)

    async def card_context(card: CardRow | None, **extra: Any) -> dict[str, Any]:
        context: dict[str, Any] = {"card": card, **extra}
        if card is None:
            return context
        project = hub.store.project(card.project)
        assert project is not None
        context.update(
            project=project,
            actions=actions_for(card.kind),
            takeover=views.takeover_command(project.path, project.session_id),
        )
        if project.session_id:
            entries = await asyncio.to_thread(views.transcript, project.session_id, project.path)
            reply = card.body if card.kind is Kind.REPLY else ""
            context.update(talk=views.conversation(entries, reply))
        if card.kind is Kind.PERMISSION:
            context.update(perm=views.permission_view(card.body), live=hub.is_waiting_for(card.id))
        return context

    def overview_context() -> dict[str, Any]:
        rows = hub.overview()
        counts = {s: sum(1 for r in rows if r.status is s) for s in Status}
        return {"rows": rows, "counts": counts, "cards": sum(r.waiting for r in rows)}

    # Focus

    @app.get("/", response_class=HTMLResponse)
    async def focus(request: Request) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        return render(request, "focus.html", await card_context(hub.next_card()))

    @app.get("/projects/{name}/card", response_class=HTMLResponse)
    async def project_card(request: Request, name: str) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """One project's next card, linked from the overview. Answering it goes
        on to the next card in the whole queue, as on the focus page."""
        _project_or_404(hub, name)
        card = hub.next_card(name)
        if card is None:
            notice = f"{name} has no card waiting."
            return render(request, "focus.html", await card_context(hub.next_card(), notice=notice))
        return render(request, "focus.html", await card_context(card))

    @app.get("/fragments/focus", response_class=HTMLResponse)
    async def focus_fragment(request: Request, shown: str = "") -> Response:  # pyright: ignore[reportUnusedFunction]
        """The next card, but only when the one on screen is done with: a card you
        are reading or typing into is never swapped away under you."""
        if shown.isdigit():
            current = hub.store.card(int(shown))
            if current is not None and current.state is CardState.OPEN:
                return Response(status_code=204)
        card = hub.next_card()
        if card is None and not shown:
            return Response(status_code=204)
        return render(request, "_focus.html", await card_context(card))

    @app.post("/cards/{card_id}/{action}", dependencies=htmx, response_class=HTMLResponse)
    async def act(  # pyright: ignore[reportUnusedFunction]
        request: Request, card_id: int, action: str, text: Annotated[str, Form()] = ""
    ) -> HTMLResponse:
        try:
            chosen = Action(action)
        except ValueError:
            raise HTTPException(status_code=404) from None
        if chosen not in BUTTON_ACTIONS:
            raise HTTPException(status_code=404)
        try:
            hub.act(card_id, chosen, text)
        except (HubError, CardError) as e:
            card = hub.store.card(card_id)
            if card is not None and card.state is CardState.OPEN:
                context = await card_context(card, error=str(e), draft=text)
                return render(request, "_focus.html", context)
            return render(
                request, "_focus.html", await card_context(hub.next_card(), notice=str(e))
            )
        return render(request, "_focus.html", await card_context(hub.next_card()))

    # Overview

    @app.get("/overview", response_class=HTMLResponse)
    async def overview(request: Request) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        return render(request, "overview.html", overview_context())

    @app.get("/fragments/overview", response_class=HTMLResponse)
    async def overview_fragment(request: Request) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        return render(request, "_overview_status.html", overview_context())

    @app.post("/projects/{name}/instruct", dependencies=htmx, response_class=HTMLResponse)
    async def instruct(  # pyright: ignore[reportUnusedFunction]
        request: Request, name: str, text: Annotated[str, Form()] = ""
    ) -> HTMLResponse:
        project = _project_or_404(hub, name)
        try:
            hub.send(name, text)
        except (HubError, CardError) as e:
            return render(request, "_instruct.html", {"p": project, "error": str(e), "draft": text})
        return render(request, "_instruct.html", {"p": project, "note": "Sent."})

    @app.post("/projects/{name}/weight", dependencies=htmx, response_class=HTMLResponse)
    async def weight(  # pyright: ignore[reportUnusedFunction]
        request: Request, name: str, weight: Annotated[str, Form()] = ""
    ) -> HTMLResponse:
        _project_or_404(hub, name)
        try:
            hub.set_weight(name, int(weight))
        except ValueError:
            p = hub.project(name)
            return render(request, "_weight.html", {"p": p, "error": "whole numbers only"})
        return render(request, "_weight.html", {"p": hub.project(name), "note": "saved"})

    @app.post("/projects/{name}/takeover", dependencies=htmx, response_class=HTMLResponse)
    async def takeover(name: str) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """Open the session in Ghostty on this machine, for the card's take-over link."""
        p = _project_or_404(hub, name)
        if not p.session_id:
            return HTMLResponse('<span class="error">no session to take over yet</span>')
        failed = await views.open_in_ghostty(p.path, p.session_id)
        if failed:
            return HTMLResponse(f'<span class="error">{escape(failed)}</span>')
        return HTMLResponse('<span class="note">opened in Ghostty</span>')

    # The raw things every card links to

    @app.get("/projects/{name}/transcript", response_class=HTMLResponse)
    async def transcript(request: Request, name: str) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        p = _project_or_404(hub, name)
        entries = (
            await asyncio.to_thread(views.transcript, p.session_id, p.path) if p.session_id else []
        )
        return render(request, "transcript.html", {"p": p, "entries": entries})

    @app.get("/projects/{name}/diff", response_class=HTMLResponse)
    async def diff(request: Request, name: str) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        p = _project_or_404(hub, name)
        return render(request, "diff.html", {"p": p, "d": await views.git_diff(p.path)})

    return app


def _project_or_404(hub: Hub, name: str) -> ProjectRow:
    try:
        return hub.project(name)
    except HubError:
        raise HTTPException(status_code=404) from None
