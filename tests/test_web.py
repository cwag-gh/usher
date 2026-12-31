from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from usher import cli, git, push, views, web
from usher.agent import Image, PermissionAsk, SessionListener, TurnResult
from usher.cards import Action, CardState, Kind, RunState
from usher.hub import Hub
from usher.update import Updates
from usher.web import create_app

from conftest import (
    ScriptedAgent,
    Transcript,
    asks,
    card_row,
    commit,
    fake_gh,
    gh_calls,
    git_out,
    make_origin,
    make_repo,
    reading,
    run_git,
    until,
    waits,
)

pytestmark = pytest.mark.anyio
HX = {"HX-Request": "true"}


@pytest.fixture
async def client(hub: Hub) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=create_app(hub))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
        yield c


def card_ids(html: str) -> list[str]:
    return re.findall(r'hx-post="/cards/(\d+)/', html)


def shown_card(page: httpx.Response) -> int:
    [card] = set(re.findall(r'<article [^>]*data-card="(\d+)"', page.text))
    return int(card)


async def test_focus_says_when_nothing_waits(client: httpx.AsyncClient) -> None:
    r = await client.get("/")
    assert r.status_code == 200
    assert "Nothing needs you" in r.text
    assert 'href="/overview"' in r.text


async def test_focus_shows_exactly_one_card_and_reply_shows_the_next(
    hub: Hub, client: httpx.AsyncClient
) -> None:
    for project in ("alpha", "beta"):
        r = await client.post(f"/projects/{project}/instruct", data={"text": "go"}, headers=HX)
        assert "Sent." in r.text
    await hub.drain()

    page = (await client.get("/")).text
    assert set(card_ids(page)) == {str(hub.queue()[0].id)}
    assert "beta" in page
    assert "echo: go" in page
    for link in (
        '<a href="/projects/beta" title="This session',
        "/projects/beta/diff",
        "/projects/beta/gitgui",
        "claude --resume ",
    ):
        assert link in page

    first = hub.queue()[0].id
    r = await client.post(f"/cards/{first}/reply", data={"text": "more"}, headers=HX)
    assert r.status_code == 200
    # The next card as of the reply. The reply's own answer may already have
    # raised a newer card while the page was rendered.
    [shown] = set(card_ids(r.text))
    assert shown != str(first)
    assert card_row(hub.store, int(shown)).state is CardState.OPEN
    assert 'id="focus"' in r.text
    await hub.drain()
    assert any(c.body == "echo: more" for c in hub.queue())


def bar_of(html: str) -> str:
    start = html.index('<header id="bar"')
    return html[start : html.index("</header>", start)]


async def test_the_card_pages_bar_says_whose_card_and_swaps_with_it(
    hub: Hub, client: httpx.AsyncClient
) -> None:
    """The bar over the card page names the card's project in its colour, says
    what the card asks, and keeps the way to the next card and the overview.
    A response that shows another card brings that card's bar."""
    for project in ("alpha", "beta"):
        await client.post(f"/projects/{project}/instruct", data={"text": "go"}, headers=HX)
    await hub.drain()
    [first, second] = hub.queue()
    hues = {name: views.hue(hub.project(name).colour) for name in hub.names}
    page = (await client.get("/")).text
    bar = bar_of(page)
    assert f'class="bar has-project" style="--hue: {hues[first.project]}"' in bar
    assert (
        f'<span class="repo">{first.project}</span><span class="sep">: </span>'
        '<span class="words">Titled: go</span>' in bar
    )
    assert "finished its turn" not in bar  # a reply, the usual card: the title has the room
    assert 'class="kind' not in bar and 'class="waited"' in bar
    next_card = (
        f'<a href="/next?after={first.id}" title="1 other card waiting">'
        'next card<span class="pill is-waiting">1</span></a>'
    )
    assert next_card in bar
    assert ">overview <kbd>⌘↑</kbd></a>" in bar  # with its key
    assert "hx-swap-oob" not in bar
    assert "card-head" not in page  # the bar says it instead

    r = await client.post(f"/cards/{first.id}/close", headers=HX)
    bar = bar_of(r.text)
    assert 'hx-swap-oob="true"' in bar
    assert f'style="--hue: {hues[second.project]}"' in bar
    assert f'<span class="repo">{second.project}</span>' in bar
    assert "other card" not in bar
    assert f'<a href="/next?after={second.id}">next card</a>' in bar

    r = await client.post(f"/cards/{second.id}/close", headers=HX)
    bar = bar_of(r.text)
    assert 'class="bar"' in bar  # no card: no colour
    assert ">overview <kbd>⌘↑</kbd></a>" in bar


async def test_pasted_images_go_with_an_instruction_and_a_reply(
    hub: Hub, client: httpx.AsyncClient, agent: ScriptedAgent
) -> None:
    shot = ("images", ("shot.png", b"\x89PNG-bytes", "image/png"))
    no_file = ("images", ("", b"", "application/octet-stream"))  # an empty file field
    r = await client.post(
        "/projects/alpha/instruct", data={"text": "look"}, files=[shot, no_file], headers=HX
    )
    assert "Sent." in r.text
    await hub.drain()
    assert agent.sent[-1].images == (Image("image/png", b"\x89PNG-bytes"),)
    page = (await client.get("/overview")).text
    assert "You said: look [1 image]" in page
    assert 'hx-encoding="multipart/form-data"' in page

    [card] = hub.queue()
    page = (await client.get("/")).text
    assert '<form class="answer takes-images"' in page
    assert '<input type="file" name="images"' in page
    r = await client.post(f"/cards/{card.id}/reply", files=[shot], headers=HX)  # no words
    await hub.drain()
    assert (agent.sent[-1].prompt, len(agent.sent[-1].images)) == ("", 1)

    # Not an image: refused, and the box keeps its words and asks for its images back.
    text_file = ("images", ("notes.txt", b"hello", "text/plain"))
    r = await client.post(
        "/projects/alpha/instruct", data={"text": "and this"}, files=[text_file], headers=HX
    )
    assert "notes.txt is not a PNG, JPEG, GIF or WebP image." in r.text
    assert 'data-images="instruct-alpha" data-unsent' in r.text
    assert ">and this</textarea>" in r.text


async def test_empty_reply_keeps_the_card_open(hub: Hub, client: httpx.AsyncClient) -> None:
    await client.post("/projects/alpha/instruct", data={"text": "go"}, headers=HX)
    await hub.drain()
    [card] = hub.queue()
    r = await client.post(f"/cards/{card.id}/reply", data={"text": "  "}, headers=HX)
    assert "Write a reply first." in r.text
    assert card_row(hub.store, card.id).state is CardState.OPEN
    # The error is the card's, not the box to the usher agent's in the bar.
    start = r.text.index('<div id="usher-ask"')
    box = r.text[start : r.text.index("<nav>", start)]
    assert 'name="text" value=""' in box
    assert "error" not in box


async def test_poll_leaves_an_open_card_alone(hub: Hub, client: httpx.AsyncClient) -> None:
    r = await client.get("/fragments/focus?shown=")
    assert r.status_code == 204  # nothing shown, nothing waiting
    await client.post("/projects/alpha/instruct", data={"text": "go"}, headers=HX)
    await hub.drain()
    r = await client.get("/fragments/focus?shown=")
    assert r.status_code == 200
    [card_id] = card_ids(r.text)[:1]
    r = await client.get(f"/fragments/focus?shown={card_id}")
    assert r.status_code == 204
    await client.post(f"/cards/{card_id}/close", headers=HX)
    r = await client.get(f"/fragments/focus?shown={card_id}")
    assert r.status_code == 200
    assert "Nothing needs you" in r.text


async def test_permission_card_buttons(
    hub: Hub, agent: ScriptedAgent, client: httpx.AsyncClient
) -> None:
    agent.then(asks("make deploy", rules=("Bash(make deploy)",)))
    await client.post("/projects/alpha/instruct", data={"text": "ship"}, headers=HX)
    await until(lambda: hub.queue())
    page = (await client.get("/")).text
    assert "make deploy" in page
    assert "Always allow in this repo <kbd>⌘⇧↩</kbd>" in page
    # The rule it would keep, to edit, hidden until the button opens it.
    assert re.search(r'<form class="allow-repo"[^>]* hidden>', page)
    assert ">Bash(make deploy)</textarea>" in page
    card_id = hub.queue()[0].id
    r = await client.post(f"/cards/{card_id}/deny", headers=HX)
    assert r.status_code == 200
    await hub.drain()
    [reply] = hub.queue()
    assert (reply.kind, reply.body) == (Kind.REPLY, "permission: deny")


async def test_always_allow_in_this_repo_saves_the_rule_as_edited(
    hub: Hub, agent: ScriptedAgent, client: httpx.AsyncClient
) -> None:
    agent.then(asks("pytest -q tests", rules=("Bash(pytest -q tests)",)))
    await client.post("/projects/alpha/instruct", data={"text": "test"}, headers=HX)
    await until(lambda: hub.queue())
    card_id = hub.queue()[0].id
    page = (await client.get("/")).text
    # The session's own rule allows only this command; Usher's is offered.
    assert ">Bash(pytest -q tests)</textarea>" in page
    assert '<a href="/projects/alpha/rules" target="_blank">alpha\'s rules</a>' in page

    # A rule that does not read: the editor again, open, with what was written.
    r = await client.post(f"/cards/{card_id}/allow-repo", data={"rules": "Bash(pytest"}, headers=HX)
    assert "is not a rule" in r.text
    assert re.search(r'<form class="allow-repo"[^>]*hx-trigger="[^"]*">', r.text)  # not hidden
    assert ">Bash(pytest</textarea>" in r.text
    assert hub.is_waiting_for(card_id)

    r = await client.post(
        f"/cards/{card_id}/allow-repo", data={"rules": "Bash(pytest:*)"}, headers=HX
    )
    assert "Allowed. alpha and its tasks are not asked again for Bash(pytest:*)." in r.text
    await hub.drain()
    assert [rule.rule for rule in hub.store.rules("alpha")] == ["Bash(pytest:*)"]
    assert card_row(hub.store, card_id).answer == "allow-repo"


async def test_a_repos_rules_page_lists_what_they_allowed_and_removes_one(
    hub: Hub, agent: ScriptedAgent, client: httpx.AsyncClient
) -> None:
    r = await client.get("/projects/alpha/rules")
    assert "No rules yet" in r.text
    kept = hub.store.add_rule("alpha", "Bash(pytest:*)", hub.clock(), None)
    hub.store.add_rule("alpha", "WebSearch", hub.clock(), None)
    agent.then(asks("pytest -x"))
    await client.post("/projects/alpha/instruct", data={"text": "test"}, headers=HX)
    await hub.drain()

    page = (await client.get("/projects/alpha/rules")).text
    assert "alpha's rules" in page
    assert "<code>Bash(pytest:*)</code>" in page
    assert '<td class="num" title="Requests it allowed with no card">1</td>' in page
    assert '<code class="asked">pytest -x</code>' in page
    assert "1 request in all" in page
    overview = (await client.get("/overview")).text
    assert '<a href="/projects/alpha/rules" target="_blank"' in overview

    r = await client.post(f"/projects/alpha/rules/{kept}/remove", headers=HX)
    assert "Removed Bash(pytest:*): alpha&#39;s sessions are asked for it again." in r.text
    assert "<code>Bash(pytest:*)</code>" not in r.text
    assert [rule.rule for rule in hub.store.rules("alpha")] == ["WebSearch"]
    r = await client.post(f"/projects/beta/rules/{kept}/remove", headers=HX)
    assert "That rule is gone." in r.text
    assert (await client.get("/projects/nope/rules")).status_code == 404


async def test_the_poll_follows_a_card_into_its_merged_successor(
    hub: Hub, client: httpx.AsyncClient
) -> None:
    for project in ("beta", "alpha"):  # beta outranks alpha in the queue
        await client.post(f"/projects/{project}/instruct", data={"text": "go"}, headers=HX)
    await hub.drain()
    [shown] = hub.store.open_cards("alpha")
    hub._turn_ended("alpha", TurnResult(None, "More.", False, answered=False))  # pyright: ignore[reportPrivateUsage]
    [merged] = hub.store.open_cards("alpha")
    r = await client.get(f"/fragments/focus?shown={shown.id}")
    assert set(card_ids(r.text)) == {str(merged.id)}  # not beta's card, ahead in the queue


async def test_take_over_waits_until_the_project_is_not_working(
    hub: Hub, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def never(path: Path, session_id: str) -> str | None:
        raise AssertionError("must not open a terminal while working")

    monkeypatch.setattr(views, "open_in_ghostty", never)
    hub.store.set_session_id("alpha", "s-1")
    hub.store.set_state("alpha", RunState.WORKING)
    r = await client.post("/projects/alpha/takeover", headers=HX)
    assert "alpha is working. Take it over when its card comes." in r.text


async def test_a_working_session_has_stop_on_its_page_and_its_row(
    hub: Hub, agent: ScriptedAgent, client: httpx.AsyncClient
) -> None:
    """While a session works, Stop (Esc on its page) ends its turn: its card
    comes in place, saying so. Its overview row has it too."""
    agent.then(waits(asyncio.Event()))
    await client.post("/projects/alpha/instruct", data={"text": "go"}, headers=HX)
    await until(lambda: agent.sent)
    page = await client.get("/projects/alpha")
    assert 'class="stop" hx-post="/projects/alpha/stop"' in page.text
    assert "Stop <kbd>Esc</kbd>" in page.text
    overview = await client.get("/overview")
    assert 'class="link stop" hx-post="/projects/alpha/stop"' in overview.text
    assert 'hx-confirm="Stop alpha?' in overview.text  # a row away from its work
    assert "/projects/beta/stop" not in overview.text  # idle

    r = await client.post("/projects/alpha/stop", headers=HX)
    assert r.text == '<span class="note">Stopping…</span>'
    page = await client.get("/projects/alpha")
    assert "<strong>You stopped this session.</strong>" in page.text  # its card, in place
    assert "/projects/alpha/stop" not in page.text
    r = await client.post("/projects/alpha/stop", headers=HX)
    assert r.text == (
        '<span class="error">alpha is not working, so there is nothing to stop.</span>'
    )


async def test_each_row_restarts_its_session_after_asking(
    hub: Hub, agent: ScriptedAgent, client: httpx.AsyncClient
) -> None:
    """The user, 2026-12-23: "add a 'restart session' action on each row of
    the overview: it resumes the session's conversation in a fresh claude,
    only when it's idle, and confirms first"."""
    overview = (await client.get("/overview")).text
    for name in ("alpha", "beta"):
        assert f'hx-post="/projects/{name}/restart"' in overview
    assert "hx-confirm=\"Restart alpha's session? Its claude ends" in overview
    r = await client.post("/projects/alpha/restart", headers=HX)
    assert "alpha has no claude running, so there is nothing to restart" in r.text
    await client.post("/projects/alpha/instruct", data={"text": "go"}, headers=HX)
    await hub.drain()
    r = await client.post("/projects/alpha/restart", headers=HX)
    assert r.text == (
        '<span class="note">Restarting alpha: its conversation goes on in a new claude, on '
        "test-model.</span>"
    )
    assert [why for _, why in agent.restarted] == ["asked"]
    assert (await client.post("/projects/alpha/restart")).status_code in (400, 403)


async def test_a_stop_on_its_way_shows(hub: Hub, client: httpx.AsyncClient) -> None:
    hub.store.set_session_id("alpha", "s-1")
    hub.store.set_state("alpha", RunState.WORKING)
    hub._stops["alpha"] = "you"  # pyright: ignore[reportPrivateUsage]
    page = await client.get("/projects/alpha")
    assert "Stopping…" in page.text and "/projects/alpha/stop" not in page.text
    overview = await client.get("/overview")
    assert ">stopping</span>" in overview.text and "/projects/alpha/stop" not in overview.text


async def test_a_card_shows_even_if_its_transcript_cannot_be_read(
    hub: Hub, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await client.post("/projects/alpha/instruct", data={"text": "go"}, headers=HX)
    await hub.drain()

    def broken(session_id: str, directory: Path, live: bool = False) -> list[views.Entry]:
        raise OSError("unreadable")

    monkeypatch.setattr(views, "transcript", broken)
    r = await client.get("/")
    assert r.status_code == 200
    assert "echo: go" in r.text
    assert '<div class="turn"' not in r.text


async def test_a_permission_nobody_waits_for_can_only_be_dismissed(
    hub: Hub, client: httpx.AsyncClient
) -> None:
    body = json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}, "rules": []})
    card_id = hub.store.add_card("alpha", Kind.PERMISSION, body, 1.0)
    page = (await client.get("/")).text
    assert "The session is no longer waiting for this answer." in page
    assert "Allow once" not in page
    assert ">Dismiss</button>" in page
    r = await client.post(f"/cards/{card_id}/deny", data={"dismiss": "1"}, headers=HX)
    assert "no longer waiting" not in r.text  # dismissed on purpose: nothing to report
    assert card_row(hub.store, card_id).state is CardState.STALE
    # A real answer that came too late does say so.
    other = hub.store.add_card("alpha", Kind.PERMISSION, body, 2.0)
    r = await client.post(f"/cards/{other}/allow-once", headers=HX)
    assert "The session is no longer waiting for this permission." in r.text


async def test_overview_shows_states_counts_and_controls(
    hub: Hub, client: httpx.AsyncClient
) -> None:
    await client.post("/projects/alpha/instruct", data={"text": "go"}, headers=HX)
    await hub.drain()
    page = (await client.get("/overview")).text
    # The line over the rows: what waits on you filled, as on the rows.
    assert '<span class="pill is-waiting">1 waiting</span>' in page
    assert '<span class="count">1 idle</span>' in page
    assert "0 working" not in page  # only states some project is in
    # The usher agent's line leaves the cards waiting to the bar and the rows,
    # and with nothing held out of the queue it is hidden.
    assert "<span>1 card waiting" not in page and 'class="next-card"' not in page
    assert '<p id="where" class="where-line" hidden>' in page
    assert "You said: go" in page
    assert page.count('class="instruct takes-images"') == 2
    assert page.count('class="weight"') == 2
    status = (await client.get("/fragments/overview")).text
    assert re.search(r'<div id="status-alpha" class="row-status"[^>]*hx-swap-oob="true"', status)
    assert 'id="counts" class="counts" hx-swap-oob="true"' in status
    # The top bar's "next card" follows the count.
    assert (
        '<a href="/" id="bar-next" title="1 card waiting" hx-swap-oob="true">'
        'next card<span class="pill is-waiting">1</span></a>'
    ) in status


def status_of(page: str, name: str) -> str:
    """An overview row's status: its name line, pill and lines under it."""
    found = re.search(rf'<div id="status-{name}" class="row-status".*?</div>', page, re.DOTALL)
    assert found, name
    return found.group(0)


async def test_overview_rows_show_their_state_as_a_pill_and_what_to_sort_by(
    hub: Hub, client: httpx.AsyncClient
) -> None:
    """A row's state is a pill on its name line: filled, with how long, for
    what needs you; outlined for working; grey for idle. The row carries what
    overview.js groups and sorts it by, and the page has the bar to choose
    that, the bar between its columns, and the script."""
    await client.post("/projects/alpha/instruct", data={"text": "go"}, headers=HX)
    await hub.drain()
    perm = json.dumps({"tool_name": "Bash", "tool_input": {}, "rules": []})
    hub.store.add_card("beta", Kind.PERMISSION, perm, hub.clock())
    page = (await client.get("/overview")).text
    alpha, beta = status_of(page, "alpha"), status_of(page, "beta")
    assert re.search(
        r'<span class="pill is-waiting" title="1 card waiting, the oldest since '
        r'[^"]+">waiting · \d+ d</span>',
        alpha,
    )
    assert ">asks permission · " in beta
    # beta weighs more, so its card comes first; alpha's work started with "go".
    [sent] = [e.at for e in hub.store.events("alpha") if e.type == "instruction_sent"]
    for part in (
        'data-status="waiting" data-weight="1"',
        'data-repo="alpha" data-repo-order="0" data-main',
        f'data-started="{sent}"',
        'data-place="1" data-cards="1"',
    ):
        assert part in alpha, part
    assert 'data-place="0"' in beta
    assert f"started {views.ago(sent).removesuffix(' ago')}" in alpha
    # The page: the bar to group and sort, the bar between the columns, the
    # grips to drag a row to another weight, and the script that does it.
    assert (
        '<main class="overview two-col" data-split="usher.overviewShare" data-column=".tasks">'
        in page
    )
    assert '<div class="divider" role="separator"' in page
    assert 'id="view-group"' in page and 'id="view-sort"' in page
    assert page.count('<span class="grip" draggable="true"') == 2
    assert re.search(r'<script src="/static/overview\.js\?v=\d+"></script>', page)

    # An error is filled red; a project at work is outlined; idle says since when.
    hub.store.set_state("beta", RunState.ERROR)
    [card] = hub.store.open_cards("alpha")
    hub.act(card.id, Action.CLOSE)
    hub.store.set_state("alpha", RunState.WORKING)
    page = (await client.get("/overview")).text
    assert re.search(
        r'<span class="pill is-error" title="Since [^"]+">error · \d+ d</span>',
        status_of(page, "beta"),
    )
    assert ">working</span>" in status_of(page, "alpha")
    hub.store.set_state("alpha", RunState.IDLE)
    page = (await client.get("/overview")).text
    assert re.search(
        r'<span class="pill is-idle" title="Last active [^"]+">idle · \d+ d</span>',
        status_of(page, "alpha"),
    )

    # The card page's bar counts the cards other than its own, in its own link.
    bar = bar_of((await client.get("/")).text)
    assert (
        f'<a href="/next?after={hub.queue()[0].id}">next card</a>' in bar
        and 'id="bar-next"' not in bar
    )


async def test_overview_poll_answers_nothing_when_nothing_changed(
    hub: Hub, client: httpx.AsyncClient
) -> None:
    [version] = re.findall(r"/fragments/overview\?v=(\w+)", (await client.get("/overview")).text)
    assert (await client.get(f"/fragments/overview?v={version}")).status_code == 204
    await client.post("/projects/alpha/instruct", data={"text": "go"}, headers=HX)
    await hub.drain()
    r = await client.get(f"/fragments/overview?v={version}")
    assert r.status_code == 200
    [new] = re.findall(r'id="poller" hx-get="/fragments/overview\?v=(\w+)"', r.text)
    assert new != version
    assert (await client.get(f"/fragments/overview?v={new}")).status_code == 204


async def test_overview_name_opens_the_card_or_else_the_session(
    hub: Hub, client: httpx.AsyncClient
) -> None:
    await client.post("/projects/beta/instruct", data={"text": "go"}, headers=HX)
    await hub.drain()
    page = (await client.get("/overview")).text
    # "repo: title": beta has a title from its message; alpha, with none yet,
    # shows its name alone.
    beta = (
        '<a href="/projects/beta/card" title="Open its card">'
        '<span class="repo">beta</span><span class="sep">: </span>'
        '<span class="words">Titled: go</span></a>'
    )
    assert beta in page
    alpha = (
        '<a href="/projects/alpha" title="Open its session: '
        'its work as it goes, and its card in place when it comes">'
    )
    assert alpha + '<span class="repo">alpha</span></a>' in page
    # The name is in the polled fragment, so its link follows the card.
    status = (await client.get("/fragments/overview")).text
    assert beta in status

    r = await client.get("/projects/alpha/card")
    assert "alpha has no card waiting." in r.text
    assert set(card_ids(r.text)) == {str(hub.queue()[0].id)}  # so the queue goes on

    await client.post("/projects/alpha/instruct", data={"text": "go"}, headers=HX)
    await hub.drain()
    [first, second] = hub.queue()
    assert first.project == "beta"
    page = (await client.get("/projects/alpha/card")).text
    assert set(card_ids(page)) == {str(second.id)}
    assert "has no card waiting" not in page
    assert 'title="1 other card waiting"' in page
    r = await client.get(f"/fragments/focus?shown={second.id}")
    assert r.status_code == 204  # the poll leaves it on screen

    # Answering it goes on to the next card, and the address goes back to /.
    r = await client.post(f"/cards/{second.id}/close", headers=HX)
    assert set(card_ids(r.text)) == {str(first.id)}
    assert r.headers["HX-Replace-Url"] == "/"


async def test_a_card_the_focus_holds_back_still_opens_from_its_row(
    hub: Hub, client: httpx.AsyncClient
) -> None:
    """While another project is in focus, a card is out of the queue until
    the focus ends, but its row, folded away, still says it waits, and links
    it."""
    for project in ("alpha", "beta"):
        await client.post(f"/projects/{project}/instruct", data={"text": "go"}, headers=HX)
    await hub.drain()
    [held] = hub.store.open_cards("beta")
    hub.set_focus("alpha")
    assert hub.next_card("beta") is None  # held back
    assert (
        'href="/projects/beta/card" title="Open its card"' in (await client.get("/overview")).text
    )

    # The overview counts the cards waiting as "next card" does, the queue's;
    # its line says the focus, and gives no count of what is held.
    where = (await client.get("/fragments/overview")).text
    assert '<p id="where" class="where-line" hx-swap-oob="true">' in where
    assert "staying on alpha until" in where
    assert 'data-outside="' in status_of(where, "beta")
    assert 'data-outside="' not in status_of(where, "alpha")
    assert '<span class="pill is-waiting">1 waiting</span>' in where  # beta's is not counted
    assert '<span class="pill is-waiting">1</span>' in where  # the bar's next card

    page = (await client.get("/projects/beta/card")).text
    assert set(card_ids(page)) == {str(held.id)} and "has no card waiting" not in page
    # Its session's page shows it too.
    assert set(card_ids((await client.get("/projects/beta")).text)) == {str(held.id)}
    # The poll leaves it on screen; answered, the queue goes on as before.
    assert (await client.get(f"/fragments/focus?shown={held.id}")).status_code == 204


async def three_cards(hub: Hub, client: httpx.AsyncClient) -> list[int]:
    """A queue of three: beta's card, then two of alpha's."""
    for project in ("alpha", "beta"):
        await client.post(f"/projects/{project}/instruct", data={"text": "go"}, headers=HX)
    await hub.drain()
    hub.store.add_card("alpha", Kind.REPLY, "Also done.", hub.clock())
    ids = [c.id for c in hub.queue()]
    assert len(ids) == 3
    return ids


async def click_next(client: httpx.AsyncClient, page: httpx.Response) -> httpx.Response:
    """Follow "next card" in the page's bar, as a click does."""
    [href] = re.findall(r'<a href="([^"]+)"[^>]*>next card', bar_of(page.text))
    return await client.get(href, follow_redirects=True)


async def test_next_card_walks_the_whole_queue_and_goes_round(
    hub: Hub, client: httpx.AsyncClient
) -> None:
    ids = await three_cards(hub, client)
    page = await client.get("/")
    seen = [shown_card(page)]
    for _ in range(4):
        assert 'title="2 other cards waiting">next card' in page.text  # wherever it is
        page = await click_next(client, page)
        seen.append(shown_card(page))
        # A reload, and the page's poll, stay on it.
        assert page.url.query == f"card={seen[-1]}".encode()
        assert shown_card(await client.get(str(page.url))) == seen[-1]
        assert (await client.get(f"/fragments/focus?shown={seen[-1]}")).status_code == 204
    assert seen == [*ids, *ids[:2]]
    # It only looked.
    assert [c.id for c in hub.queue()] == ids
    for c in hub.queue():
        assert c.skipped_at is None and c.snoozed_until is None and c.state is CardState.OPEN

    # From a session's page, the card after the session's.
    page = await client.get("/projects/beta")
    assert shown_card(page) == ids[0]
    assert shown_card(await click_next(client, page)) == ids[1]

    # Answering one in the middle goes on to the first, and so does its address.
    r = await client.post(f"/cards/{ids[1]}/close", headers=HX)
    assert shown_card(r) == ids[0] and r.headers["HX-Replace-Url"] == "/"
    assert shown_card(await client.get(f"/?card={ids[1]}", follow_redirects=True)) == ids[0]


async def test_next_card_from_a_card_not_in_the_queue_opens_the_first(
    hub: Hub, client: httpx.AsyncClient
) -> None:
    ids = await three_cards(hub, client)
    # Answered elsewhere since the page was drawn.
    page = await client.get(f"/?card={ids[1]}")
    hub.act(ids[1], Action.CLOSE)
    assert shown_card(await click_next(client, page)) == ids[0]
    # Set aside, and still on its session's page.
    hub.snooze(ids[0], 60)
    page = await client.get("/projects/beta")
    assert shown_card(page) == ids[0]
    assert 'title="1 other card waiting">next card' in page.text
    assert shown_card(await click_next(client, page)) == ids[2]
    # With no such card, the first; with no card at all, the empty page.
    for after in ("", "x", "9999"):
        r = await client.get(f"/next?after={after}", follow_redirects=True)
        assert shown_card(r) == ids[2]
    hub.snooze(ids[2], 60)
    r = await client.get(f"/next?after={ids[2]}", follow_redirects=True)
    assert "Nothing needs you" in r.text


async def test_next_card_walks_only_the_focus_blocks_cards(
    hub: Hub, client: httpx.AsyncClient
) -> None:
    ids = await three_cards(hub, client)
    hub.set_focus("alpha")
    page = await client.get("/projects/beta/card")  # held, opened from its row
    assert shown_card(page) == ids[0]
    assert 'title="2 other cards waiting">next card' in page.text
    seen: list[int] = []
    for _ in range(3):
        page = await click_next(client, page)
        seen.append(shown_card(page))
    assert seen == [ids[1], ids[2], ids[1]]


async def test_a_card_drawn_again_keeps_its_address(hub: Hub, client: httpx.AsyncClient) -> None:
    """Starting a focus block over a card "next card" opened leaves the page
    at that card's address, so a reload stays on it."""
    ids = await three_cards(hub, client)
    data = {"project": "alpha", "card": str(ids[2])}
    r = await client.post("/focus", data=data, headers=HX)
    assert shown_card(r) == ids[2] and "HX-Replace-Url" not in r.headers


async def test_a_reply_to_a_card_that_moved_on_is_given_back(
    hub: Hub, client: httpx.AsyncClient
) -> None:
    await client.post("/projects/alpha/instruct", data={"text": "go"}, headers=HX)
    await hub.drain()
    [card] = hub.queue()
    # An instruction from the overview answers the open card first.
    await client.post("/projects/alpha/instruct", data={"text": "do this instead"}, headers=HX)
    r = await client.post(f"/cards/{card.id}/reply", data={"text": "my long reply"}, headers=HX)
    assert "This card is already answered. Your reply was not sent: my long reply" in r.text
    await hub.drain()


async def test_overview_says_where_a_paused_project_is(hub: Hub, client: httpx.AsyncClient) -> None:
    hub.store.set_progress("alpha", "Reviewers are running; fixes come next.")
    page = (await client.get("/overview")).text
    assert "Agent said: Reviewers are running; fixes come next." in page
    status = (await client.get("/fragments/overview")).text
    assert "Agent said: Reviewers are running; fixes come next." in status


async def test_a_closed_row_shows_what_you_said_and_what_came_back(
    hub: Hub, client: httpx.AsyncClient
) -> None:
    long = "Add a password reset flow\nwith an email link. " + "More words. " * 40
    await client.post("/projects/alpha/instruct", data={"text": long}, headers=HX)
    await hub.drain()
    status = (await client.get("/fragments/overview")).text
    # "You said" on one line, cut with an ellipsis; the reply's first line under it.
    [said] = re.findall(r'<p class="last" title="[^"]*">(.*?)</p>', status, re.S)
    assert said.startswith("You said: Add a password reset flow with an email link. More")
    assert said.endswith("…")
    assert len(said) == len("You said: ") + 240
    reply = "Agent said: echo: Add a password reset flow"
    assert f'<p class="reply" title="{reply}">{reply}</p>' in status
    # A card that came with no message of yours says so.
    hub.store.add_card("beta", Kind.REPLY, "Done.", hub.clock())
    status = (await client.get("/fragments/overview")).text
    assert '<p class="last none">No instruction yet.</p>' in status_of(status, "beta")
    # Both show with the row closed: no rule hides them until it opens.
    css = (Path(web.__file__).parent / "static" / "usher.css").read_text()
    assert ".row:not(.open)" not in css


async def test_a_repos_own_row_is_compact_when_it_has_nothing_for_you(
    hub: Hub, client: httpx.AsyncClient
) -> None:
    """Idle with nothing for you, a repo's own session is one line, its name
    and idle pill, its tools under ⋯ still. It stays while its tasks have
    rows, as the way to send work to the repo's own folder; a card of its
    own brings it back in full."""
    hue = views.PROJECT_HUES[0]  # alpha's, the first in usher.toml
    page = (await client.get("/overview")).text
    alpha = status_of(page, "alpha")
    assert f'data-main data-compact data-repo-hue="{hue}"' in alpha
    assert '<span class="repo">alpha</span></a>' in alpha
    assert 'class="pill is-idle"' in alpha
    assert 'class="last' not in alpha and 'class="started"' not in alpha
    assert 'aria-label="Instruction for alpha"' in page
    # The row names whose box it is, so its placeholder need not.
    assert 'placeholder="Instruction (⌘↩ to send; paste images)"' in page
    assert 'placeholder="Instruction for' not in page

    make_repo(hub.project("alpha").path)
    await client.post("/projects/alpha/tasks", data={"text": "fix the login bug"}, headers=HX)
    await hub.drain()
    page = (await client.get("/overview")).text
    alpha = status_of(page, "alpha")
    assert "data-compact" in alpha and 'aria-label="Instruction for alpha"' in page
    # Grouped by repo, the task's heading takes the repo's colour.
    task = status_of(page, "alpha-fix-login-bug")
    assert 'data-repo="alpha"' in task and f'data-repo-hue="{hue}"' in task
    assert '<span class="pill is-waiting">1 waiting</span>' in page
    assert '<span class="count">2 idle</span>' in page  # alpha and beta, compact
    assert 'id="status-alpha"' in (await client.get("/fragments/overview")).text

    hub.send("alpha", "and the logs")
    await hub.drain()
    alpha = status_of((await client.get("/fragments/overview")).text, "alpha")
    assert "data-compact" not in alpha
    assert "You said: and the logs" in alpha


async def test_a_repos_own_session_says_it_works_in_the_repos_folder(
    hub: Hub, client: httpx.AsyncClient
) -> None:
    """A repo's own row says where its session works, after its name: a house
    (the repo's own folder; its whole path in the tooltip and the open row,
    not its name again) and the branch checked out there, which follows a
    checkout. A task's row has no such mark: its open row says it has a
    worktree and a branch of its own. The bars over their pages say the
    same, a task's with its branch, and a repo's own card is marked too."""
    alpha = make_repo(hub.project("alpha").path)
    where = views.home_path(alpha)
    page = (await client.get("/overview")).text
    row = status_of(page, "alpha")  # compact, idle: still marked
    home = (
        '<span class="home" title="The repo\'s own session: it works in '
        f"{where} itself, on whatever branch is checked out there (main now)."
    )
    assert home in row
    assert '</svg><span class="on">main</span></span>' in row
    assert 'class="folder"' not in row and f">{alpha.name}/<" not in row  # its name is beside it
    assert f"The repo's own session, in <code>{where}</code> itself" in page
    # beta's folder is not a repo: the house, and no branch.
    beta = status_of(page, "beta")
    assert 'class="home"' in beta and 'class="on"' not in beta

    # Read each time the rows are drawn, so the poll brings a checkout.
    run_git(alpha, "checkout", "-q", "-b", "spike")
    status = status_of((await client.get("/fragments/overview")).text, "alpha")
    assert '<span class="on">spike</span>' in status

    await client.post("/projects/alpha/tasks", data={"text": "fix the login bug"}, headers=HX)
    hub.send("alpha", "and the logs")
    await hub.drain()
    task = hub.project("alpha-fix-login-bug")
    page = (await client.get("/overview")).text
    assert '<span class="on">spike</span>' in status_of(page, "alpha")
    assert 'class="home"' not in status_of(page, task.name)
    assert (
        f"A task, on its own branch <code>{task.branch}</code>, in its own worktree "
        f"<code>{views.home_path(task.path)}</code>." in page
    )

    # Over their cards: the house and the branch, or the task's branch.
    page = (await client.get("/projects/alpha/card")).text
    assert '<span class="on">spike</span>' in bar_of(page)
    assert 'class="card card-reply own"' in page
    page = (await client.get(f"/projects/{task.name}/card")).text
    bar = bar_of(page)
    assert 'class="home"' not in bar
    assert (
        f'<span class="branch" title="A task: it works on its own branch, {task.branch}, '
        f'in its own worktree, {views.home_path(task.path)}.">'
    ) in bar
    assert f'</svg><span class="on">{task.branch}</span></span>' in bar
    assert 'class="card card-reply"' in page
    # And over the repo's other pages, as its session's.
    bar = bar_of((await client.get("/projects/alpha")).text)
    assert '<span class="on">spike</span>' in bar


async def test_an_open_row_shows_its_recent_history(
    hub: Hub, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = (await client.get("/overview")).text
    # Empty on the page; ⋯ asks for it when it opens the row.
    [placeholder] = re.findall(
        r'<div id="log-alpha" class="row-log" ([^>]*)>(.*?)</div>', page, re.S
    )
    assert placeholder[0].startswith('hx-get="/fragments/log/alpha" ')  # no version of its own yet
    assert 'hx-trigger="row-open, every 5s' in placeholder[0]
    assert placeholder[1] == ""  # empty, so the page says "Loading…" until it comes
    assert "htmx.trigger(row.querySelector('.row-log'), 'row-open')" in page
    assert "No session yet." in (await client.get("/fragments/log/alpha")).text

    said: list[views.Entry] = [
        views.Said("user", "go"),
        views.ToolCall("Bash", "make test", "make test", "ok"),
        views.Said("assistant", "**Done.** It works.\n\nMore."),
    ]

    monkeypatch.setattr(views, "transcript", reading(said))
    hub.store.set_session_id("alpha", "s-1")
    r = await client.get("/fragments/log/alpha")
    assert '<span class="said you" title="go">go</span>' in r.text
    assert (
        '<span class="said agent" title="**Done.** It works. More.">Done. It works.</span>'
        in r.text
    )
    assert '<span class="tools">1 tool</span>' in r.text
    # Asked again while open: nothing, until the transcript changes.
    [version] = re.findall(r'hx-get="/fragments/log/alpha\?v=(\w+)"', r.text)
    assert (await client.get(f"/fragments/log/alpha?v={version}")).status_code == 204
    said.append(views.Said("user", "and then?"))
    r = await client.get(f"/fragments/log/alpha?v={version}")
    assert r.status_code == 200
    assert r.text.index("Done. It works.") < r.text.index("and then?")  # newest last
    assert '<span class="said agent none" title="">no reply yet</span>' in r.text
    said.clear()  # a transcript that cannot be read reads as empty
    assert "Nothing said yet." in (await client.get("/fragments/log/alpha")).text
    assert (await client.get("/fragments/log/nope")).status_code == 404


async def test_weight_control(hub: Hub, client: httpx.AsyncClient) -> None:
    r = await client.post("/projects/alpha/weight", data={"weight": "7"}, headers=HX)
    assert "Saved." in r.text
    assert hub.project("alpha").weight == 7
    r = await client.post("/projects/alpha/weight", data={"weight": "lots"}, headers=HX)
    assert "Whole numbers only." in r.text
    assert hub.project("alpha").weight == 7


async def test_an_instruction_to_a_working_session_is_queued_on_its_row(
    hub: Hub, agent: ScriptedAgent, client: httpx.AsyncClient
) -> None:
    """While a turn runs, the row's Send says Queue; what is queued shows on
    the row, polled, with "take back", and goes when the turn ends."""
    page = (await client.get("/overview")).text
    assert '<button type="submit" id="send-alpha" class="send">Send</button>' in page
    release = asyncio.Event()
    agent.then(waits(release))
    r = await client.post("/projects/alpha/instruct", data={"text": "go"}, headers=HX)
    assert "Sent." in r.text
    assert ">Queue</button>" in r.text
    r = await client.post("/projects/alpha/instruct", data={"text": "and then this"}, headers=HX)
    assert "Queued: it goes when its turn ends." in r.text
    assert "></textarea>" in r.text  # the box is empty again
    off = (await client.get("/fragments/overview")).text
    assert "Queued for when its turn ends: and then this" in off
    assert 'id="send-alpha" class="send" title="alpha is working' in off
    assert '<button type="submit" id="send-beta" class="send" hx-swap-oob="true">Send' in off

    release.set()
    await hub.drain()
    assert agent.sent[-1].prompt == "and then this"
    on_again = (await client.get("/fragments/overview")).text
    assert "Queued" not in on_again
    assert '<button type="submit" id="send-alpha" class="send" hx-swap-oob="true">Send' in on_again


async def test_a_queued_message_is_taken_back_into_the_box(
    hub: Hub, agent: ScriptedAgent, client: httpx.AsyncClient
) -> None:
    release = asyncio.Event()
    agent.then(waits(release))
    await client.post("/projects/alpha/instruct", data={"text": "go"}, headers=HX)
    await client.post("/projects/alpha/instruct", data={"text": "on second thought"}, headers=HX)
    [held] = hub.held("alpha")
    page = (await client.get("/overview")).text
    assert f'hx-post="/held/{held.id}/take-back" hx-target="#instruct-alpha"' in page
    r = await client.post(f"/held/{held.id}/take-back", headers=HX)
    assert ">on second thought</textarea>" in r.text
    assert "Taken back" in r.text
    r = await client.post(f"/held/{held.id}/take-back", headers=HX)
    assert "not held any more" in r.text
    release.set()
    await hub.drain()
    assert [s.prompt for s in agent.sent] == ["go"]
    assert (await client.post("/held/999/take-back", headers=HX)).status_code == 404


async def test_posts_need_htmx_and_a_local_host(client: httpx.AsyncClient) -> None:
    r = await client.post("/projects/alpha/instruct", data={"text": "go"})
    assert r.status_code == 403
    r = await client.get("/", headers={"Host": "evil.example"})
    assert r.status_code == 400


async def test_with_a_key_only_a_browser_that_has_it_acts(
    hub: Hub, agent: ScriptedAgent, tmp_path: Path
) -> None:
    """A command a session runs can reach the hub on 127.0.0.1 and add htmx's
    header; it has no browser, and so not the key, which the browser keeps
    from the link the hub prints at its start."""
    key = web.hub_key(tmp_path / "relays")
    assert (tmp_path / "relays" / web.KEY_FILE).stat().st_mode & 0o777 == 0o600
    assert web.hub_key(tmp_path / "relays") == key  # kept: a restart needs no new link
    app = create_app(hub, key=key, cookie=web.key_cookie(8765))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as c:
        page = (await c.get("/overview")).text  # pages show; they do not act
        assert "no key: open the hub's key link" in page
        r = await c.post("/projects/alpha/instruct", data={"text": "go"}, headers=HX)
        assert (r.status_code, r.json()["detail"]) == (403, web.NO_KEY)
        c.cookies.set("usher_key_8765", "guess")
        assert (await c.post("/projects/alpha/instruct", headers=HX)).status_code == 403
        c.cookies.clear()
        assert (await c.get("/key/guess")).status_code == 403
        await hub.drain()
        assert agent.sent == []

        r = await c.get(f"/key/{key}")
        assert (r.status_code, r.headers["location"]) == (303, "/overview")
        kept = r.headers["set-cookie"]
        assert kept.startswith(f"usher_key_8765={key};")
        assert "HttpOnly" in kept and "SameSite=strict" in kept
        assert "no key" not in (await c.get("/overview")).text
        r = await c.post("/projects/alpha/instruct", data={"text": "go"}, headers=HX)
        assert r.status_code == 200
        await hub.drain()
        assert [s.prompt for s in agent.sent] == ["go"]
        # The key goes with htmx's header, not in its place.
        assert (await c.post("/projects/alpha/instruct", data={"text": "x"})).status_code == 403


async def test_unknown_things_are_404(client: httpx.AsyncClient) -> None:
    assert (await client.get("/projects/nope/diff")).status_code == 404
    assert (await client.get("/projects/nope/card")).status_code == 404
    assert (await client.post("/cards/1/explode", headers=HX)).status_code == 404
    assert (await client.post("/cards/1/supersede", headers=HX)).status_code == 404


async def test_a_sessions_page_shows_one_line_per_tool_call(
    hub: Hub, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    said = [
        views.Said("user", "go"),
        views.ToolCall("Bash", "ls -la", "ls -la", "a.py"),
        views.ToolCall("Read", "x.py", "{}", "no such file", failed=True),
        views.Said("assistant", "**Done.**"),
    ]

    monkeypatch.setattr(views, "transcript", reading(said))
    hub.store.set_session_id("alpha", "s-1")
    page = (await client.get("/projects/alpha")).text
    assert '<summary><span class="tool-name">Bash</span> ls -la</summary>' in page
    assert page.count('<details class="tool') == 2
    assert '<details class="tool failed" id="step-0-1">' in page
    assert "<strong>Done.</strong>" in page


async def test_card_shows_the_turn_that_raised_it(
    hub: Hub, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await client.post("/projects/alpha/instruct", data={"text": "go"}, headers=HX)
    await hub.drain()
    said = [
        views.Said("user", "go"),
        views.ToolCall("Bash", "make test", "make test", "ok"),
        views.Said("assistant", "echo: go"),
    ]

    monkeypatch.setattr(views, "transcript", reading(said))
    page = (await client.get("/")).text
    assert '<section class="conversation">' in page
    assert '<span class="tool-name">Bash</span> make test' in page
    assert page.count("echo: go") == 1  # on the card, not repeated above it
    assert '<p class="asked" title="go">You said: go</p>' in page
    assert "earlier turn" not in page
    assert "<script>showCard()</script>" in page
    assert "Skip <kbd>⌘→</kbd>" in page  # the keys that skip it and close it
    assert "Close <kbd>⌘⌫</kbd>" in page


async def test_takeover_opens_ghostty(
    hub: Hub, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[tuple[Path, str]] = []
    failure: list[str] = []

    async def fake_open(path: Path, session_id: str) -> str | None:
        opened.append((path, session_id))
        return failure[0] if failure else None

    monkeypatch.setattr(views, "open_in_ghostty", fake_open)
    r = await client.post("/projects/alpha/takeover", headers=HX)
    assert "No session to take over yet." in r.text
    assert opened == []

    hub.store.set_session_id("alpha", "s-1")
    r = await client.post("/projects/alpha/takeover", headers=HX)
    assert r.text == '<span class="note">Opened in Ghostty.</span>'
    assert opened == [(hub.project("alpha").path, "s-1")]

    failure.append("Unable to find application named 'Ghostty' <x>")
    r = await client.post("/projects/alpha/takeover", headers=HX)
    assert "Unable to find application named &#39;Ghostty&#39; &lt;x&gt;" in r.text
    assert (await client.post("/projects/alpha/takeover")).status_code == 403


async def test_a_card_shows_the_project_files_its_reply_links_to(
    hub: Hub, client: httpx.AsyncClient
) -> None:
    (hub.project("alpha").path / "PLAN.md").write_text("# The plan\n\nStep **one**.\n")
    await client.post("/projects/alpha/instruct", data={"text": "plain"}, headers=HX)
    await hub.drain()
    page = (await client.get("/")).text
    # No links, so the column is hidden until its changes tab is asked for.
    assert '<main id="focus" style=' in page
    assert '<aside class="artifacts" aria-label="Files and changes" hidden>' in page
    assert '<div class="divider" role="separator"' in page  # drag it to share the width
    [card] = hub.queue()
    hub.act(card.id, Action.REPLY, "see [the plan](PLAN.md)")
    await hub.drain()

    page = (await client.get("/")).text
    assert '<main id="focus" class="with-artifacts"' in page
    assert '<section class="artifact" data-href="PLAN.md">' in page
    assert "Step <strong>one</strong>." in page
    r = await client.get("/projects/alpha/file", params={"path": "PLAN.md"})
    assert "Step <strong>one</strong>." in r.text
    for outside in ("../usher.db", "missing.md", "/etc/hosts"):
        r = await client.get("/projects/alpha/file", params={"path": outside})
        assert r.status_code == 404, outside


async def test_a_sound_the_reply_links_to_plays_beside_the_card(
    hub: Hub, client: httpx.AsyncClient
) -> None:
    alpha = hub.project("alpha").path
    (alpha / "sounds").mkdir()
    (alpha / "sounds" / "error.wav").write_bytes(b"RIFF" + bytes(range(256)) * 4)
    (alpha / "page.html").write_text("<script>alert(1)</script>")
    (alpha.parent / "outside.wav").write_bytes(b"RIFF")
    await client.post("/projects/alpha/instruct", data={"text": "make a sound"}, headers=HX)
    await hub.drain()
    [card] = hub.queue()
    hub.act(card.id, Action.REPLY, "Listen to [the error sound](sounds/error.wav).")
    await hub.drain()

    page = (await client.get("/")).text
    assert '<section class="artifact" data-href="sounds/error.wav">' in page
    src = "/projects/alpha/media?path=sounds/error.wav"
    assert f'<audio class="artifact-audio" controls preload="metadata" src="{src}">' in page
    r = await client.get("/projects/alpha/file", params={"path": "sounds/error.wav"})
    assert f'src="{src}"' in r.text

    r = await client.get(src)
    assert (r.status_code, r.headers["content-type"]) == (200, "audio/wav")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.content == (alpha / "sounds" / "error.wav").read_bytes()
    r = await client.get(src, headers={"Range": "bytes=4-7"})  # Safari plays by ranges
    assert (r.status_code, r.content) == (206, bytes(range(4)))
    # Only sounds and images, and only the project's.
    for path in ("page.html", "../outside.wav", "missing.wav", "/etc/hosts"):
        r = await client.get("/projects/alpha/media", params={"path": path})
        assert r.status_code == 404, path


async def test_an_image_the_reply_links_to_shows_beside_the_card(
    hub: Hub, client: httpx.AsyncClient
) -> None:
    """However large, as a screenshot is; and a Markdown file's own images
    show too, from the project."""
    alpha = hub.project("alpha").path
    (alpha / "docs").mkdir()
    png = b"\x89PNG\r\n\x1a\n" + bytes(700_000)
    (alpha / "docs" / "shot.png").write_bytes(png)
    (alpha / "docs" / "drawing.svg").write_text("<svg><script>alert(1)</script></svg>")
    (alpha / "README.md").write_text("# Alpha\n\n![The overview](docs/shot.png)\n")
    await client.post("/projects/alpha/instruct", data={"text": "a screenshot"}, headers=HX)
    await hub.drain()
    [card] = hub.queue()
    hub.act(
        card.id, Action.REPLY, "See [the screenshot](docs/shot.png) and [the readme](README.md)."
    )
    await hub.drain()

    page = (await client.get("/")).text
    src = "/projects/alpha/media?path=docs/shot.png"
    assert f'<img class="artifact-image" src="{src}" alt="docs/shot.png">' in page
    assert f'src="{src}" alt="The overview"' in page  # the README's image
    r = await client.get("/projects/alpha/file", params={"path": "README.md"})
    assert f'src="{src}" alt="The overview"' in r.text

    r = await client.get(src)
    assert (r.status_code, r.headers["content-type"]) == (200, "image/png")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.content == png
    # An SVG shows too, and opened on its own, its script cannot run.
    r = await client.get("/projects/alpha/media", params={"path": "docs/drawing.svg"})
    assert (r.status_code, r.headers["content-type"]) == (200, "image/svg+xml")
    policy = r.headers["content-security-policy"]
    assert "sandbox" in policy and "default-src 'none'" in policy and "script" not in policy
    r = await client.get("/projects/alpha/media", params={"path": "README.md"})
    assert r.status_code == 404  # only sounds and images


async def test_a_cards_changes_tab_lists_the_files_then_their_diffs(
    hub: Hub, client: httpx.AsyncClient
) -> None:
    alpha = hub.project("alpha").path
    make_repo(alpha)
    (alpha / "README.md").write_text("changed\n")
    (alpha / "src" / "app").mkdir(parents=True)
    (alpha / "src" / "app" / "new.py").write_text("x = 1\n")
    await client.post("/projects/alpha/instruct", data={"text": "go"}, headers=HX)
    await hub.drain()
    page = (await client.get("/")).text
    # Read when the tab opens, not with the card.
    assert '<section class="artifact changes" data-src="/projects/alpha/changes">' in page
    # The card's "changes" opens them on a page of their own; its "beside",
    # in the column (base.html).
    assert '<a href="/projects/alpha/diff" target="_blank" title="What the session changed' in page
    assert 'class="show-changes"' in page

    tab = (await client.get("/projects/alpha/changes")).text
    assert "2 files changed" in tab
    # By folder, as a file tree: the folder once, in full, its file under it
    # by name; the top of the repo's files last. The diffs follow that order.
    assert '<div class="folder" style="--depth: 0" title="src/app/">src/<wbr>app/<wbr></div>' in tab
    assert (
        '<a href="#change-1" style="--depth: 1"><span class="path" title="src/app/new.py">'
        '<span class="base">new.py</span></span><span class="tag">not tracked</span>'
    ) in tab
    assert (
        '<a href="#change-2" style="--depth: 0"><span class="path" title="README.md">'
        '<span class="base">README.md</span></span><span class="tag">not committed</span>'
    ) in tab
    assert (
        '<details class="change-file" id="change-1" data-path="src/app/new.py">' in tab
    )  # folded beside the card
    assert '<span class="dir">src/app/</span><span class="base">new.py</span>' in tab  # over it
    assert '<span class="d-add" data-n="1">+x = 1</span>' in tab
    assert "on its own page" in tab
    page = (await client.get("/projects/alpha/diff")).text
    assert (
        '<details class="change-file" id="change-2" data-path="README.md" open>' in page
    )  # open on its own page
    assert "on its own page" not in page
    # There, all but the totals is folded, leaving the list of files the room.
    assert '<details class="change-about">' in page
    assert "<summary title=" in page and "2 files changed" in page
    assert "change-about" not in tab


async def test_changes_since_your_last_message(
    hub: Hub, agent: ScriptedAgent, client: httpx.AsyncClient
) -> None:
    """Each message of yours keeps the files as they were when it went out;
    the changes offer what the session did since, beside the whole branch."""
    alpha = make_repo(hub.project("alpha").path)

    async def first(prompt: str, listener: SessionListener) -> str:
        (alpha / "one.txt").write_text("1\n2\n")
        return "done"

    async def second(prompt: str, listener: SessionListener) -> str:
        (alpha / "one.txt").write_text("1\n2b\n")
        (alpha / "two.txt").write_text("2\n")
        return "done"

    tab = "/projects/alpha/changes"
    assert "since your last message" not in (await client.get(tab)).text  # none sent yet
    agent.then(first).then(second)
    hub.send("alpha", "go")
    await hub.drain()
    hub.send("alpha", "fix the second line")
    await hub.drain()
    whole = (await client.get(tab)).text
    assert "<strong>whole branch</strong>" in whole
    assert "&amp;since=last" in whole
    assert '<span class="d-add" data-n="1">+1</span>' in whole
    since = (await client.get(tab, params={"since": "last"})).text
    assert "<strong>since your last message</strong>" in since
    assert "2 files changed" in since
    assert '<span class="d-del" data-n="2">-2</span>' in since
    assert '<span class="d-add" data-n="2">+2b</span>' in since
    assert '<span class="d-ctx" data-n="1"> 1</span>' in since
    page = (await client.get("/projects/alpha/diff", params={"since": "last"})).text
    assert "since your last message</strong>" in page and "2 files changed" in page

    # What the usher agent sends by itself is no message of yours.
    hub.send("alpha", "carry on", heading="From the usher agent.")
    await hub.drain()
    assert "2 files changed" in (await client.get(tab, params={"since": "last"})).text


async def test_a_message_goes_where_its_files_cannot_be_kept(
    hub: Hub, agent: ScriptedAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    alpha = make_repo(hub.project("alpha").path)
    hub.send("alpha", "one")
    await hub.drain()
    assert await git.kept_snapshot(alpha, "alpha") is not None

    async def fails(path: Path) -> tuple[str | None, int]:
        return None, 0

    monkeypatch.setattr(git, "snapshot", fails)
    hub.send("alpha", "two")
    await hub.drain()
    assert [s.prompt for s in agent.sent] == ["one", "two"]
    # The older one would pass for this message's.
    assert await git.kept_snapshot(alpha, "alpha") is None


async def test_a_finished_tasks_kept_files_go(hub: Hub) -> None:
    alpha = make_repo(hub.project("alpha").path)
    task = await hub.start_task("alpha", "fix the login")
    await hub.drain()
    assert await git.kept_snapshot(alpha, task) is not None
    await hub.discard_task(task)
    assert await git.kept_snapshot(alpha, task) is None


async def test_a_message_that_did_not_go_says_so(hub: Hub, client: httpx.AsyncClient) -> None:
    """The page keeps the comments that went with it (comments.js)."""
    card = hub.store.add_card("alpha", Kind.REPLY, "Done.", hub.clock())
    r = await client.post(f"/cards/{card}/reply", data={"text": " "}, headers=HX)
    assert r.headers["X-Usher-Unsent"] == "yes"
    r = await client.post("/projects/alpha/instruct", data={"text": " "}, headers=HX)
    assert r.headers["X-Usher-Unsent"] == "yes"
    r = await client.post(f"/cards/{card}/reply", data={"text": "ok"}, headers=HX)
    assert "X-Usher-Unsent" not in r.headers
    await hub.drain()
    r = await client.post(f"/cards/{card}/reply", data={"text": "again"}, headers=HX)
    assert "was not sent" in r.text and r.headers["X-Usher-Unsent"] == "yes"


async def test_a_file_cut_short_links_to_all_of_it(
    hub: Hub, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    alpha = hub.project("alpha").path
    make_repo(alpha)
    (alpha / "big.txt").write_text("".join(f"{i}\n" for i in range(10)))
    monkeypatch.setattr(views, "FILE_LINE_LIMIT", 4)
    tab = (await client.get("/projects/alpha/changes")).text
    assert "6 more lines not shown." in tab
    link = f'<a href="/projects/alpha/diff?at={alpha}&amp;file=big.txt" target="_blank">'
    assert link + "See all of it</a>" in tab
    page = (
        await client.get("/projects/alpha/diff", params={"at": str(alpha), "file": "big.txt"})
    ).text
    assert '<span class="d-add" data-n="10">+9</span>' in page  # its last line
    assert "not shown" not in page
    assert "all the changes</a>" in page


async def test_changes_follow_the_session_to_the_worktree_it_edits_in(
    hub: Hub, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A session in alpha's main checkout that does its work in a worktree.
    alpha = hub.project("alpha").path
    make_repo(alpha)
    other = alpha.parent / "alpha_worktrees" / "fix"
    run_git(alpha, "worktree", "add", "-q", "-b", "fix-it", str(other))
    (other / "README.md").write_text("fixed\n")
    run_git(other, "commit", "-qam", "fix it")
    said = [
        views.Said("user", "fix it"),
        views.ToolCall("Edit", "README.md", "", "ok", file=str(other / "README.md")),
    ]

    monkeypatch.setattr(views, "transcript", reading(said))
    hub.store.set_session_id("alpha", "s-1")

    tab = (await client.get("/projects/alpha/changes")).text
    assert "where the session last edited a file" in tab
    assert "On <code>fix-it</code> since <code>main</code>" in tab
    assert "1 file changed" in tab
    show_own = f'hx-get="/projects/alpha/changes?at={alpha}"'
    assert show_own in tab  # one click back to its own checkout

    tab = (await client.get("/projects/alpha/changes", params={"at": str(alpha)})).text
    assert "the session's own checkout" in tab
    assert "no changes" in tab
    page = (await client.get("/projects/alpha/diff")).text
    assert f'<a href="/projects/alpha/diff?at={alpha}">' in page
    r = await client.get("/projects/alpha/changes", params={"at": "/etc"})
    assert r.status_code == 404  # only the repo's own checkouts

    # git gui opens on the same checkout the changes show.
    opened: list[Path] = []

    async def fake_gui(path: Path) -> str | None:
        opened.append(path)
        return None if len(opened) == 1 else "git: 'gui' is not a git command."

    monkeypatch.setattr(views, "open_git_gui", fake_gui)
    assert f'hx-post="/projects/alpha/gitgui?at={alpha}"' in tab  # the tab's own button
    r = await client.post("/projects/alpha/gitgui", headers=HX)
    assert r.text == f'<span class="note">Opened git gui on {views.home_path(other)}.</span>'
    r = await client.post("/projects/alpha/gitgui", params={"at": str(alpha)}, headers=HX)
    assert r.text == '<span class="error">git: &#39;gui&#39; is not a git command.</span>'
    assert opened == [other, alpha]
    assert (
        await client.post("/projects/alpha/gitgui", params={"at": "/etc"}, headers=HX)
    ).status_code == 404
    assert (await client.post("/projects/alpha/gitgui")).status_code == 403


async def test_a_tasks_work_is_merged_and_pushed_from_its_changes(
    hub: Hub, client: httpx.AsyncClient
) -> None:
    alpha = make_repo(hub.project("alpha").path)
    origin = make_origin(alpha)
    name = await hub.start_task("alpha", "add a thing")
    await hub.drain()
    task = hub.project(name).path
    commit(task, "a.txt", "a\n")
    at = str(task)

    tab = (await client.get(f"/projects/{name}/changes")).text
    assert f'hx-post="/projects/{name}/merge?at={at}"' in tab
    assert 'hx-confirm="Merge add-thing into main and push main to origin/main?"' in tab
    assert ">merge into main and push</button>" in tab
    assert f'class="link open-pr" data-src="/projects/{name}/pr?at={at}"' in tab
    assert f'hx-post="/projects/{name}/gitgui?at={alpha}"' in tab  # where main is
    assert ">git gui on main</button>" in tab
    page = (await client.get(f"/projects/{name}/diff")).text
    assert ">merge into main and push</button>" in page
    assert "link open-pr" not in page  # a pull request is drafted beside a card only
    card = (await client.get(f"/projects/{name}/card")).text
    assert '<button type="button" class="tab" hidden>pull request</button>' in card
    assert '<section class="artifact pull-request" hidden></section>' in card
    # On main itself, in alpha's own checkout: main to bring up to date and push.
    own = (await client.get("/projects/alpha/changes")).text
    assert ">sync and push main</button>" in own
    assert "link open-pr" not in own

    assert (await client.post(f"/projects/{name}/merge", params={"at": at})).status_code == 403
    r = await client.post(f"/projects/{name}/merge", params={"at": at}, headers=HX)
    said = "Merged add-thing into main (a fast-forward). Pushed 1 commit to origin/main."
    assert r.text == f'<span class="note">{said}</span>'
    assert git_out(origin, "rev-parse", "main") == git_out(task, "rev-parse", "HEAD")
    # Merged, so closing the task's card takes its worktree and branch away.
    [waiting] = [c for c in hub.queue() if c.project == name]
    await client.post(f"/cards/{waiting.id}/close", headers=HX)
    await hub.drain()
    assert not task.exists()
    assert git_out(alpha, "branch", "--list", "add-thing") == ""


async def test_nothing_is_merged_under_a_working_session(
    hub: Hub, agent: ScriptedAgent, client: httpx.AsyncClient
) -> None:
    make_repo(hub.project("alpha").path)
    release = asyncio.Event()
    agent.then(waits(release))
    name = await hub.start_task("alpha", "add a thing")
    task = hub.project(name).path
    commit(task, "a.txt", "a\n")
    r = await client.post(f"/projects/{name}/merge", params={"at": str(task)}, headers=HX)
    assert r.text == f'<span class="error">{name} is working. Try again when its card comes.</span>'
    assert git_out(task, "rev-parse", "main") != git_out(task, "rev-parse", "HEAD")
    release.set()
    await hub.drain()
    r = await client.post(f"/projects/{name}/merge", params={"at": str(task)}, headers=HX)
    assert "main has no upstream, so nothing was pushed." in r.text
    r = await client.post("/projects/beta/merge", headers=HX)  # not a repo at all
    assert r.text == '<span class="error">There is no branch here to merge or push.</span>'


async def test_a_pull_request_is_drafted_beside_the_card_then_created(
    hub: Hub,
    agent: ScriptedAgent,
    client: httpx.AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gh = fake_gh(tmp_path / "gh", monkeypatch)
    alpha = make_repo(hub.project("alpha").path)
    origin = make_origin(alpha)
    name = await hub.start_task("alpha", "add a thing")
    await hub.drain()
    task = hub.project(name).path
    at = {"at": str(task)}
    tab = (await client.get(f"/projects/{name}/pr", params=at)).text
    assert "has no commits that <code>origin/main</code> lacks" in tab
    assert agent.one_offs == []  # nothing to draft from, so nothing asked
    commit(task, "a.txt", "a\n", "Add a")

    tab = (await client.get(f"/projects/{name}/pr", params=at)).text
    assert '<form class="pr-form"' in tab
    assert 'name="title" value="Drafted title"' in tab
    assert ">Drafted body.</textarea>" in tab
    assert "Claude drafted it from the commits" in tab
    [(request, system)] = agent.one_offs
    assert "Its commits, oldest first:\n\nAdd a" in request
    assert system == push.DRAFT_SYSTEM
    # Opened again, the same draft, without asking again, even from a hub
    # started since; "draft again" asks.
    await client.get(f"/projects/{name}/pr", params=at)
    restarted = httpx.ASGITransport(app=create_app(hub))
    async with httpx.AsyncClient(transport=restarted, base_url="http://localhost") as again:
        tab = (await again.get(f"/projects/{name}/pr", params=at)).text
    assert 'name="title" value="Drafted title"' in tab
    assert len(agent.one_offs) == 1
    await client.get(f"/projects/{name}/pr", params={**at, "fresh": "1"})
    assert len(agent.one_offs) == 2
    agent.one_off_error = RuntimeError("no model today")
    tab = (await client.get(f"/projects/{name}/pr", params={**at, "fresh": "1"})).text
    assert "Claude could not draft it (no model today). Write it here instead." in tab
    assert 'name="title" value=""' in tab

    edited = {"title": "Add a, edited", "body": "Because a was missing."}
    r = await client.post(
        f"/projects/{name}/pr", params=at, data={**edited, "title": " "}, headers=HX
    )
    assert "Give the pull request a title." in r.text
    assert ">Because a was missing.</textarea>" in r.text  # the draft comes back as sent
    r = await client.post(f"/projects/{name}/pr", params=at, data=edited, headers=HX)
    assert (
        'Created pull request\n  <a href="https://github.com/o/r/pull/7" target="_blank">#7</a>'
        in r.text
    )
    assert (gh / "gh-body.txt").read_text() == "Because a was missing."
    assert git_out(origin, "rev-parse", "add-thing") == git_out(task, "rev-parse", "HEAD")
    assert any(c[:2] == ["pr", "create"] for c in gh_calls(gh))

    tab = (await client.get(f"/projects/{name}/pr", params=at)).text
    assert "#7</a>, open:\n  Add a, edited</p>" in tab
    assert f'hx-post="/projects/{name}/pr/push?at={task}"' in tab
    commit(task, "b.txt", "b\n")
    r = await client.post(f"/projects/{name}/pr/push", params=at, headers=HX)
    assert r.text == '<span class="note">Pushed add-thing to origin.</span>'
    assert git_out(origin, "rev-parse", "add-thing") == git_out(task, "rev-parse", "HEAD")
    assert (await client.post(f"/projects/{name}/pr", params=at, data=edited)).status_code == 403


async def test_pages_carry_their_projects_colour(hub: Hub, client: httpx.AsyncClient) -> None:
    alpha, beta = views.PROJECT_HUES[:2]  # in usher.toml order
    page = (await client.get("/overview")).text
    # Repos' own rows, marked to stand out from tasks' rows.
    assert f'<section class="row own" data-name="alpha" style="--hue: {alpha}">' in page
    assert f'<section class="row own" data-name="beta" style="--hue: {beta}">' in page
    await client.post("/projects/beta/instruct", data={"text": "go"}, headers=HX)
    await hub.drain()
    assert f'style="--hue: {beta}"' in (await client.get("/")).text
    assert f'style="--hue: {alpha}"' in (await client.get("/projects/alpha/diff")).text


async def test_new_task_and_finish_from_the_overview(hub: Hub, client: httpx.AsyncClient) -> None:
    make_repo(hub.project("alpha").path)
    # The page reloads to show the task's row, and Firefox would put the
    # instruction back in the box, or in another row's, unless told not to.
    page = (await client.get("/overview")).text
    assert page.count('<textarea name="text" rows="2" autocomplete="off"') == 2
    r = await client.post("/projects/alpha/tasks", data={"text": "fix the login bug"}, headers=HX)
    assert r.headers["HX-Refresh"] == "true"
    assert "Started alpha-fix-login-bug." in r.text
    await hub.drain()
    page = (await client.get("/overview")).text
    # The task's row is named for its repo, with its branch in the tooltip.
    assert (
        '<span class="repo" title="A task in a worktree of alpha, on branch fix-login-bug">'
        'alpha</span><span class="sep">: </span>'
    ) in page
    assert 'hx-post="/projects/alpha-fix-login-bug/finish"' in page
    hue = views.PROJECT_HUES[2]  # after alpha and beta
    assert f'<section class="row" data-name="alpha-fix-login-bug" style="--hue: {hue}">' in page

    task = hub.project("alpha-fix-login-bug")
    (task.path / "x.txt").write_text("not committed\n")
    r = await client.post("/projects/alpha-fix-login-bug/finish", headers=HX)
    assert (
        r.text
        == '<span class="error">alpha-fix-login-bug has changes that are not committed.</span>'
    )
    r = await client.post("/projects/beta/tasks", data={"text": "go"}, headers=HX)
    assert "not in a git repository" in r.text
    assert ">go</textarea>" in r.text  # the instruction is kept


async def test_a_repo_is_added_from_under_the_overviews_rows(
    hub: Hub, client: httpx.AsyncClient, tmp_path: Path
) -> None:
    page = (await client.get("/overview")).text
    # Under the rows, closed until clicked.
    rows, form = page.index('id="row-list"'), page.index('<details class="add-repo">')
    assert rows < form < page.index("</aside>")
    assert '<form hx-post="/repos" hx-target="closest .add-repo"' in page
    (tmp_path / "api").mkdir()
    api = make_repo(tmp_path / "api")

    # A refusal comes back in the form, open, with what was typed.
    r = await client.post("/repos", data={"path": "api", "name": "the-api"}, headers=HX)
    assert "HX-Refresh" not in r.headers
    assert '<details class="add-repo" open>' in r.text
    assert "whole path, such as ~/dev/api" in r.text
    assert 'value="api"' in r.text and 'value="the-api"' in r.text

    r = await client.post("/repos", data={"path": str(api), "name": ""}, headers=HX)
    assert r.headers["HX-Refresh"] == "true"  # the page reloads, and shows its row
    assert "Added api." in r.text
    assert hub.names == ["alpha", "beta", "api"]
    page = (await client.get("/overview")).text
    assert '<section class="row own" data-name="api"' in page
    assert 'id="status-api"' in (await client.get("/fragments/overview")).text


async def test_pages_ask_for_the_current_stylesheet(client: httpx.AsyncClient) -> None:
    """The stylesheet's and script's addresses carry their versions, so a
    browser never pairs new markup with a stylesheet it kept from before."""
    page = (await client.get("/overview")).text
    found = {
        name: re.search(rf'"(/static/{re.escape(name)}\?v=\d+)"', page)
        for name in ("usher.css", "htmx.min.js")
    }
    for name, match in found.items():
        assert match is not None, name
        r = await client.get(match.group(1))
        assert r.status_code == 200, name


async def test_a_changed_stylesheet_gets_a_new_address_without_a_restart(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The version is read for each page, not once when its template is first
    compiled: on 2026-12-01 a merged stylesheet kept its old address until the
    hub restarted, so the browser kept the old file."""
    css = tmp_path / "static" / "usher.css"
    css.parent.mkdir()
    css.write_text("body {}")
    monkeypatch.setattr(web, "HERE", tmp_path)

    def address() -> str:
        found = re.search(r'"/static/usher\.css\?v=(\d+)"', page)
        assert found is not None
        return found.group(1)

    os.utime(css, ns=(1_000_000_000, 1_000_000_000))
    page = (await client.get("/overview")).text
    assert address() == "1000000000"
    os.utime(css, ns=(2_000_000_000, 2_000_000_000))
    page = (await client.get("/overview")).text
    assert address() == "2000000000"


async def test_old_cards_open_their_sessions_at_their_turn(
    hub: Hub, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await client.post("/projects/alpha/instruct", data={"text": "go"}, headers=HX)
    await hub.drain()
    [card] = hub.queue()
    await client.post(f"/cards/{card.id}/close", headers=HX)
    page = (await client.get("/cards")).text
    link = f'href="/projects/alpha?card={card.id}"'
    assert link in page
    assert '<span class="repo">alpha</span>: Titled: go' in page  # its title when closed
    assert '<h2 class="day">' in page  # a heading for the card's day
    assert '<a href="/cards">old cards</a>' in page

    said: list[views.Entry] = [views.Said("user", "go"), views.Said("assistant", "echo: go")]

    monkeypatch.setattr(views, "transcript", reading(said))
    page = (await client.get(f"/projects/alpha?card={card.id}")).text
    assert '<div class="turn marked-turn" id="turn-0"' in page
    assert "&marked=0" in poll_url(page)  # kept when its turns are drawn again
    # Where a transcript was linked before, its session's page is now.
    r = await client.get(f"/projects/alpha/transcript?card={card.id}")
    assert (r.status_code, r.headers["location"]) == (303, f"/projects/alpha?card={card.id}")
    r = await client.get("/projects/alpha/transcript")
    assert (r.status_code, r.headers["location"]) == (303, "/projects/alpha")


def cli_folder(directory: Path) -> str:
    """The folder the CLI names for a directory, where the SDK's lookup looks."""
    return re.sub(r"[^a-zA-Z0-9]", "-", os.path.realpath(directory))


@pytest.mark.parametrize("copy", [True, False], ids=["a copy left behind", "no copy"])
async def test_a_moved_sessions_card_and_transcript_follow_the_file_it_writes(
    hub: Hub,
    agent: ScriptedAgent,
    client: httpx.AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    copy: bool,
) -> None:
    """Usher's own session began in another checkout of its repo, so the CLI
    writes its transcript under that directory's name, not the project's. A
    copy under the project's own name, if one was left, no longer grows. While
    it works its card shows the latest turn, and once the work is done and
    closed its transcript still has the turn the card came from."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    projects = tmp_path / "claude" / "projects"
    session_id = str(uuid.uuid4())
    hub.store.set_session_id("alpha", session_id)
    live = Transcript(projects / "-old-checkout" / f"{session_id}.jsonl", session_id)
    live.add("user", "Earlier work")
    live.add("assistant", "The earlier work is done.")
    if copy:
        # Where the SDK's lookup by the project's directory looks first.
        stale = projects / cli_folder(hub.project("alpha").path) / f"{session_id}.jsonl"
        stale.parent.mkdir(parents=True)
        shutil.copy(live.path, stale)
        os.utime(stale, (1_000_000_000, 1_000_000_000))

    async def works(prompt: str, listener: SessionListener) -> str:
        live.add("user", prompt)
        live.add("assistant", "Working on the newest step.")
        await listener.ask_permission(PermissionAsk("Bash", {"command": "make check"}, ()))
        live.add("assistant", "All done: the newest step is in.")
        return "All done: the newest step is in."

    agent.then(works)
    await client.post("/projects/alpha/instruct", data={"text": "Do the newest step"}, headers=HX)
    await until(hub.queue)

    # While it works: its permission card, and the transcript, are up to date.
    [asking] = hub.queue()
    page = (await client.get("/projects/alpha/card")).text
    assert "Working on the newest step." in page
    assert "You said: Do the newest step" in page
    page = (await client.get("/projects/alpha")).text
    assert "Working on the newest step." in page

    # Once it is done, and its card closed, the transcript still shows it.
    await client.post(f"/cards/{asking.id}/allow-once", headers=HX)
    await hub.drain()
    [done] = hub.queue()
    await client.post(f"/cards/{done.id}/close", headers=HX)
    assert hub.queue() == []
    page = (await client.get(f"/projects/alpha?card={done.id}")).text
    assert "All done: the newest step is in." in page
    assert '<div class="turn marked-turn" id="turn-1"' in page


async def test_the_top_bars_read_old_cards_next_card_overview(
    hub: Hub, client: httpx.AsyncClient
) -> None:
    await client.post("/projects/alpha/instruct", data={"text": "go"}, headers=HX)
    await hub.drain()
    for path in ("/overview", "/"):  # the top nav, and the card page's bar
        page = (await client.get(path)).text
        links = re.findall(
            r'<a href="(?:/cards|/|/next\?after=\d+|/overview)"[^>]*>([a-z ]*[a-z])', page
        )
        assert links[:3] == ["old cards", "next card", "overview"], path


async def test_usher_in_the_top_bars_goes_to_the_overview(
    hub: Hub, client: httpx.AsyncClient
) -> None:
    await client.post("/projects/alpha/instruct", data={"text": "go"}, headers=HX)
    await hub.drain()
    [card] = hub.queue()
    paths = ("/overview", "/", "/cards", "/projects/alpha")
    pages = [(await client.get(path)).text for path in paths]
    closed = (await client.post(f"/cards/{card.id}/close", headers=HX)).text  # the bar with no card
    for page in [*pages, closed]:
        assert re.findall(r'<a href="([^"]*)" class="brand">Usher</a>', page) == ["/overview"]


async def test_every_page_has_the_one_bar_pinned_at_the_top(
    hub: Hub, client: httpx.AsyncClient
) -> None:
    """The overview, the card page, a session's page and the other pages share
    one bar, pinned at the top. A project's page says whose it is in its
    colour; what the card page's bar does with its card it does on a
    session's page too, which is the same view."""
    await client.post("/projects/alpha/instruct", data={"text": "go"}, headers=HX)
    await hub.drain()
    hub.set_focus("alpha")
    paths = (
        "/overview",
        "/",
        "/projects/alpha",
        "/cards",
        "/projects/alpha/diff",
        "/projects/alpha/file?path=notes.md",
    )
    (hub.project("alpha").path / "notes.md").write_text("# Notes\n")
    pages = {path: (await client.get(path)).text for path in paths}
    for path, page in pages.items():
        assert page.count('<header id="bar"') == 1, path
        assert 'class="top"' not in page, path  # the old header is gone
    hue = views.hue(hub.project("alpha").colour)
    session = bar_of(pages["/projects/alpha"])
    assert f'class="bar has-project" style="--hue: {hue}"' in session
    assert (
        '<span class="repo">alpha</span><span class="sep">: </span>'
        '<span class="words">Titled: go</span>' in session
    )
    assert '<span class="kind">changes</span>' in bar_of(pages["/projects/alpha/diff"])
    assert '<span class="kind">notes.md</span>' in bar_of(
        pages["/projects/alpha/file?path=notes.md"]
    )
    # The bar names a project's page; the page does not name it again.
    for path in ("/projects/alpha", "/projects/alpha/diff", "/projects/alpha/file"):
        page = next(text for p, text in pages.items() if p.startswith(path))
        assert "<h1>alpha " not in page, path
    for path in ("/overview", "/cards"):
        assert '<header id="bar" class="bar">' in pages[path], path  # no project: plain
    for path in ("/overview", "/cards"):
        bar = bar_of(pages[path])
        assert 'id="usher-ask"' not in bar and "staying on" not in bar, path
    for path in ("/", "/projects/alpha"):
        card_bar = bar_of(pages[path])
        assert 'id="usher-ask"' in card_bar and "staying on alpha" in card_bar, path
    css = (Path(web.__file__).parent / "static" / "usher.css").read_text()
    assert re.search(r"\n\.bar \{\n  position: sticky;\n  top: 0;", css)


async def test_not_now_stay_here_and_the_holding_screen(
    hub: Hub, client: httpx.AsyncClient
) -> None:
    for project in ("alpha", "beta"):
        await client.post(f"/projects/{project}/instruct", data={"text": "go"}, headers=HX)
    await hub.drain()
    beta, alpha = [c.id for c in hub.queue()]
    page = (await client.get("/")).text
    assert f'hx-post="/cards/{beta}/snooze" hx-vals=\'{{"minutes": "60"}}\'' in page
    assert "focus 90 min</button>" in page

    r = await client.post(f"/cards/{beta}/snooze", data={"minutes": "60"}, headers=HX)
    assert set(card_ids(r.text)) == {str(alpha)}  # the next card shows
    r = await client.post("/focus", data={"project": "alpha", "card": str(alpha)}, headers=HX)
    assert "staying on alpha" in r.text
    assert set(card_ids(r.text)) == {str(alpha)}  # the same card stays on screen

    # Set aside, its one card leaves the page on the block, with no other
    # project's card.
    await client.post(f"/cards/{alpha}/snooze", data={"minutes": "60"}, headers=HX)
    page = (await client.get("/")).text
    assert "Staying on alpha, which is" in page
    assert "2 cards set aside; the next comes back at" in page
    # Dealt with, the card page is alpha's session, where its next one comes.
    await client.post(f"/cards/{alpha}/close", headers=HX)
    r = await client.get("/")
    assert (r.status_code, r.headers["Location"]) == (303, "/projects/alpha")
    r = await client.post("/focus/leave", headers=HX)
    assert hub.focus() is None
    assert "Nothing needs you." in r.text


def aside_of(page: str, name: str) -> str:
    """An open row's line of cards set aside or skipped."""
    found = re.search(rf'<div id="aside-{name}" class="row-aside".*?</div>', page, re.DOTALL)
    assert found, name
    return " ".join(found.group(0).split())


def note_of(page: str, name: str) -> str | None:
    """A row's note, on its name line, of its cards set aside or skipped."""
    found = re.search(r'<span class="aside-note"[^>]*>(.*?)</span>', status_of(page, name))
    return found.group(1) if found else None


async def test_an_open_row_brings_back_a_card_set_aside_or_skipped(
    hub: Hub, client: httpx.AsyncClient
) -> None:
    for project in ("alpha", "beta"):
        await client.post(f"/projects/{project}/instruct", data={"text": "go"}, headers=HX)
    await hub.drain()
    beta, alpha = [c.id for c in hub.queue()]
    page = (await client.get("/overview")).text
    assert "Bring back now" not in page  # nothing is out of its place
    assert aside_of(page, "beta") == '<div id="aside-beta" class="row-aside"></div>'
    assert note_of(page, "beta") is None

    # Set aside with "not now": when it is back, and the button. Closed, the
    # row says how many are set aside.
    await client.post(f"/cards/{beta}/snooze", data={"minutes": "60"}, headers=HX)
    [until] = [c.snoozed_until or 0.0 for c in hub.parked()]
    page = (await client.get("/overview")).text
    line = aside_of(page, "beta")
    assert note_of(page, "beta") == "1 set aside"
    assert f"Its card is set aside</span> · back at {views.when(until)} ·" in line
    assert (
        f'<button type="button" class="link" hx-post="/cards/{beta}/bring-back" hx-swap="none"'
        in line
    )
    assert "Bring back now" not in aside_of((await client.get("/overview")).text, "alpha")

    # Brought back, it is first again, and the answer redraws the rows as a
    # poll does: the line goes, the row waits again, the poller moves on.
    r = await client.post(f"/cards/{beta}/bring-back", headers=HX)
    assert [c.id for c in hub.queue()] == [beta, alpha]
    assert aside_of(r.text, "beta") == (
        '<div id="aside-beta" class="row-aside" hx-swap-oob="true"></div>'
    )
    assert ">waiting · " in status_of(r.text, "beta")
    assert 'id="poller" hx-get="/fragments/overview?v=' in r.text

    # Skipped: after how many cards it comes up. Closed, the row says so too.
    await client.post(f"/cards/{beta}/skip", headers=HX)
    page = (await client.get("/overview")).text
    line = aside_of(page, "beta")
    assert "Its card was skipped · back after 1 other card · <button" in line
    assert note_of(page, "beta") == "1 skipped"
    await client.post(f"/cards/{beta}/bring-back", headers=HX)
    assert [c.id for c in hub.queue()] == [beta, alpha]

    # Held while alpha is in focus: back when the focus ends, not before.
    await client.post(f"/cards/{beta}/skip", headers=HX)
    hub.set_focus("alpha", minutes=30)
    focus = hub.focus()
    assert focus is not None and focus.until is not None
    line = aside_of((await client.get("/overview")).text, "beta")
    assert (
        f"Its card is held · back when the focus on alpha ends, at {views.when(focus.until)}"
    ) in line and "Bring back now" not in line
    hub.clear_focus()
    # With another card set aside, the closed row counts both.
    other = hub.store.add_card("beta", Kind.REPLY, "Done.", hub.clock())
    hub.snooze(other, 60)
    assert note_of((await client.get("/overview")).text, "beta") == "1 set aside · 1 skipped"

    # A card that stopped waiting meanwhile: the rows are redrawn without it.
    await client.post(f"/cards/{beta}/close", headers=HX)
    r = await client.post(f"/cards/{beta}/bring-back", headers=HX)
    assert r.status_code == 200 and f"/cards/{beta}/bring-back" not in r.text
    assert f"/cards/{other}/bring-back" in r.text


async def test_the_usher_chat_is_scrolled_by_the_page_with_a_jump_to_the_latest(
    client: httpx.AsyncClient,
) -> None:
    """The chat no longer scrolls itself to the foot each time it is drawn,
    which pulled you down from what you were reading: overview.js keeps its
    place (test_browser.py), and the button to jump to the latest sits over
    the log's foot, hidden until you scroll up."""
    page = (await client.get("/overview")).text
    chat = re.search(
        r'<div class="usher-chat">.*?</div>\s*<form class="usher-say takes-images"', page, re.DOTALL
    )
    assert chat
    assert 'id="usher-log"' in chat.group(0)
    assert '<button type="button" id="usher-jump" class="jump" hidden' in chat.group(0)
    log = (await client.get("/fragments/usher")).text
    assert 'id="usher-log"' in log and "scrollTop" not in log


async def test_raw_pages_render(hub: Hub, client: httpx.AsyncClient) -> None:
    assert "No session yet" in (await client.get("/projects/alpha")).text
    r = await client.get("/projects/alpha/diff")
    assert r.status_code == 200
    assert '<p class="error">fatal: not a git repository' in r.text


async def test_merge_and_close_from_a_tasks_card(
    hub: Hub, agent: ScriptedAgent, client: httpx.AsyncClient
) -> None:
    """A task's reply box names the key that merges and closes it; typed,
    "merge and close" does it too: the session merges and the task is gone,
    with no card for it. A repo's card refuses it and keeps what was typed."""
    repo = make_repo(hub.project("alpha").path)
    name = await hub.start_task("alpha", "fix the login bug")
    await hub.drain()
    task = hub.project(name).path
    commit(task, "fix.txt", "fixed\n")
    card = hub.next_card()
    assert card is not None and card.project == name
    page = (await client.get("/")).text
    # The bar names whose card it is, so the box's placeholder need not.
    placeholder = 'placeholder="Reply (⌘↩ to send; paste images; ⌘⌫ merges and finishes the task)"'
    assert placeholder in page
    assert f'aria-label="Reply to {name}"' in page  # for a screen reader, which has no bar

    async def merges(prompt: str, listener: SessionListener) -> str:
        run_git(repo, "merge", "-q", "--no-ff", "-m", "Merge", "fix-login-bug")
        return "Merged.\n\n[usher: merged]"

    agent.then(merges)
    r = await client.post(f"/cards/{card.id}/reply", data={"text": "merge and close"}, headers=HX)
    assert r.status_code == 200
    await hub.drain()
    assert not task.exists() and hub.next_card() is None
    assert "Nothing needs you" in (await client.get("/")).text

    hub.send("beta", "fix it")
    await hub.drain()
    card = hub.next_card()
    assert card is not None and card.project == "beta"
    page = (await client.get("/")).text
    assert "merges and finishes" not in page and "data-key-asks" not in page  # not a task
    r = await client.post(f"/cards/{card.id}/reply", data={"text": "merge and close"}, headers=HX)
    assert "is for tasks Usher started, and beta is not one. Nothing was sent." in r.text
    assert ">merge and close</textarea>" in r.text
    assert card_row(hub.store, card.id).state is CardState.OPEN


async def test_a_card_offers_the_replies_its_session_suggests(
    hub: Hub, agent: ScriptedAgent, client: httpx.AsyncClient
) -> None:
    """Each reply a card offers is a button over its box, numbered with its
    key, that sends it as if typed. A card that offers none has no row."""
    offered = ["Yes, merge it", 'Not "yet" <b>, it\'s early']
    card_id = hub.store.add_card("alpha", Kind.REPLY, "Merge it?", hub.clock(), offered)
    page = (await client.get("/")).text
    assert 'aria-label="Likely replies"' in page
    assert "<kbd>⌥1</kbd> Yes, merge it</button>" in page
    assert "<kbd>⌥2</kbd> Not &#34;yet&#34; &lt;b&gt;, it&#39;s early</button>" in page
    sent = [
        json.loads(v) for v in re.findall(r"class=\"suggestion\".*?hx-vals='([^']*)'", page, re.S)
    ]
    assert sent == [{"text": t} for t in offered]
    assert page.count(f'hx-post="/cards/{card_id}/reply"') == 3  # and the box's form

    r = await client.post(f"/cards/{card_id}/reply", data={"text": offered[1]}, headers=HX)
    assert r.status_code == 200
    await hub.drain()
    assert agent.sent[-1].prompt == offered[1]
    [answered] = [e.payload for e in hub.store.events("alpha") if e.type == "card_answered"]
    assert answered["by"] == "suggestion"
    assert hub.next_card() is not None
    assert "Likely replies" not in (await client.get("/")).text  # echo offers none


async def test_a_tasks_card_has_merge_and_close_and_discard(
    hub: Hub, agent: ScriptedAgent, client: httpx.AsyncClient
) -> None:
    """A task's card has "Merge and close" in place of "Close", with Close's
    key, which asks first (a click does not), and "Discard", which the page
    asks about first. A repo's card keeps "Close"."""
    repo = make_repo(hub.project("alpha").path)
    name = await hub.start_task("alpha", "fix the login bug")
    await hub.drain()
    task = hub.project(name).path
    commit(task, "fix.txt", "fixed\n")
    card = hub.next_card()
    assert card is not None
    page = (await client.get("/")).text
    assert f'hx-post="/cards/{card.id}/merge-and-close"' in page
    assert ">Merge and close <kbd>⌘⌫</kbd></button>" in page
    asks = (
        f'data-key-asks="Merge and close {name}? Its session merges fix-login-bug into the '
        'main branch, then Usher checks the merge and removes the task."'
    )
    assert asks in page
    assert f'hx-post="/cards/{card.id}/discard"' in page
    assert 'hx-confirm="Discard alpha-fix-login-bug? Its session ends' in page
    assert "Close <kbd>⌘⌫</kbd>" not in page

    # Not merged yet: the session merges, then the task goes.
    async def merges(prompt: str, listener: SessionListener) -> str:
        run_git(repo, "merge", "-q", "--no-ff", "-m", "Merge", "fix-login-bug")
        return "Merged.\n\n[usher: merged]"

    agent.then(merges)
    r = await client.post(f"/cards/{card.id}/merge-and-close", headers=HX)
    assert f"{name} is merging. Usher removes the task once it has checked the merge." in r.text
    await hub.drain()
    assert "[usher: merged]" in agent.sent[-1].prompt
    assert not task.exists() and (repo / "fix.txt").exists()

    # A repo's card: "Close", and neither of a task's buttons does anything.
    hub.send("beta", "fix it")
    await hub.drain()
    card = hub.next_card()
    assert card is not None and card.project == "beta"
    page = (await client.get("/")).text
    assert "Close <kbd>⌘⌫</kbd>" in page and "/discard" not in page
    for action in ("merge-and-close", "discard"):
        r = await client.post(f"/cards/{card.id}/{action}", headers=HX)
        assert "beta is not a task Usher started." in r.text
        assert card_row(hub.store, card.id).state is CardState.OPEN


async def test_discard_from_a_tasks_card(hub: Hub, client: httpx.AsyncClient) -> None:
    repo = make_repo(hub.project("alpha").path)
    name = await hub.start_task("alpha", "try an idea")
    await hub.drain()
    task, branch = hub.project(name).path, hub.project(name).branch
    commit(task, "idea.txt", "maybe\n")
    card = hub.next_card()
    assert card is not None
    r = await client.post(f"/cards/{card.id}/discard", headers=HX)
    assert f"Discarded {name}: its worktree and its branch {branch} are deleted." in r.text
    assert "which git keeps for a while" in r.text
    assert not task.exists() and not (repo / "idea.txt").exists()
    assert card_row(hub.store, card.id).state is CardState.CLOSED and hub.next_card() is None
    assert (await client.post("/cards/9999/discard", headers=HX)).status_code == 404
    # Its page still shows what it did, and says it is gone.
    page = (await client.get(f"/projects/{name}")).text
    assert "This task is finished" in page and 'hx-get="/fragments/live/' not in page
    assert 'class="link stay"' not in page  # nothing to stay on


def poll_url(html: str) -> str:
    """Where a session's page's one poll asks, saying what the page shows."""
    found = re.search(r'<div id="live-poll" hidden hx-get="([^"]+)"', html)
    assert found is not None
    return found.group(1).replace("&amp;", "&")


def on_page(name: str) -> dict[str, str]:
    """htmx's headers for a request from `name`'s session page."""
    return {**HX, "HX-Current-URL": f"http://127.0.0.1:8765/projects/{name}"}


async def test_a_sessions_page_shows_its_work_as_it_goes_then_its_card_in_place(
    hub: Hub, agent: ScriptedAgent, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user, 2026-12-05: "When the session is working, and you look at
    it, you should see the stuff updating, just like a claude code session.
    When the work is done, then we should see the card interface." One page
    per session, kept up to date by one poll that says what the page shows
    and gets back only what changed: a step added, a call drawn again with
    its result; then, when the card comes, the whole view, card and all.
    Answered there, the page stays on the session, at work on the reply."""
    await client.post("/projects/beta/instruct", data={"text": "go"}, headers=HX)
    await hub.drain()  # a card elsewhere, the queue's next
    said: list[views.Entry] = [views.Said("user", "go")]
    monkeypatch.setattr(views, "transcript", reading(said))
    release = asyncio.Event()
    agent.then(waits(release))
    await client.post("/projects/alpha/instruct", data={"text": "go"}, headers=HX)
    await until(lambda: hub.project("alpha").session_id)

    page = (await client.get("/projects/alpha")).text
    assert 'data-project="alpha"' in page and card_ids(page) == []
    assert "Working…" in page and '<pre class="said">go</pre>' in page
    assert 'hx-get="/fragments/focus' not in page  # one poll, its own
    url = poll_url(page)
    assert url.startswith(
        "/fragments/live/alpha?first=0&turn=0&steps=0&pending=0&waiting=0&line=working&card="
    )
    assert 'hx-trigger="every 1s"' in page
    assert (await client.get(url)).status_code == 204  # nothing new

    # A tool call: added to the turn on the page.
    said.append(views.ToolCall("Bash", "make test", "make test", None))
    r = await client.get(url)
    assert '<div hx-swap-oob="beforeend:#turn-0">' in r.text
    assert '<details class="tool pending" id="step-0-0">' in r.text
    url = poll_url(r.text)
    assert "&steps=1&pending=1&waiting=0&" in url
    assert (await client.get(url)).status_code == 204
    # Its result: that step drawn again in place, and nothing added.
    said[-1] = views.ToolCall("Bash", "make test", "make test", "ok")
    r = await client.get(url)
    assert '<details class="tool" id="step-0-0" hx-swap-oob="true">' in r.text
    assert '<pre class="result">ok</pre>' in r.text and "beforeend" not in r.text
    url = poll_url(r.text)

    # The turn ends with a card: the whole view again, the card in place.
    said.append(views.Said("assistant", "done: go"))
    release.set()
    await hub.drain()
    [card] = hub.store.open_cards("alpha")
    r = await client.get(url)
    assert r.headers["HX-Retarget"] == "#focus"
    assert r.headers["HX-Replace-Url"] == "/projects/alpha"
    assert set(card_ids(r.text)) == {str(card.id)}
    assert r.text.count("done: go") == 1  # on the card, not over it too
    assert "Working…" not in r.text  # the card says where it is
    url = poll_url(r.text)
    assert f"&card={card.id}" in url and 'hx-trigger="every 2s"' in r.text
    assert (await client.get(url)).status_code == 204  # the card waits on you

    # Answered there, the page stays on the session, at work on the reply,
    # where the card page would go on to beta's card.
    agent.then(waits(second := asyncio.Event()))
    r = await client.post(
        f"/cards/{card.id}/reply", data={"text": "more"}, headers=on_page("alpha")
    )
    assert r.headers["HX-Replace-Url"] == "/projects/alpha"
    assert 'data-project="alpha"' in r.text and card_ids(r.text) == []
    assert "Working…" in r.text
    second.set()
    await hub.drain()


async def test_a_sessions_page_keeps_up_as_turns_end_and_never_shows_one_twice(
    hub: Hub, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session's page shows its last few turns, and the earlier ones over
    them when asked. A new turn is added after the page's. A read that comes
    back short, as of a file half written or moved, draws the page's turns
    again, so none ever shows twice."""
    said: list[views.Entry] = []
    for n in range(1, 6):
        said += [views.Said("user", f"ask {n}"), views.Said("assistant", f"answer {n}")]
    monkeypatch.setattr(views, "transcript", reading(said))
    hub.store.set_session_id("alpha", "s-1")
    page = (await client.get("/projects/alpha")).text
    assert "answer 2" not in page and "answer 3" in page
    assert 'hx-get="/fragments/turns/alpha?to=2"' in page and "2 earlier turns" in page
    earlier = (await client.get("/fragments/turns/alpha?to=2")).text
    assert "answer 1" in earlier and "answer 2" in earlier and "answer 3" not in earlier
    assert 'id="turn-0"' in earlier
    assert "Idle, with nothing waiting." in page
    assert "What's next here?" in page  # its own box
    assert "claude --resume s-1" in page  # and how to take it over
    url = poll_url(page)
    assert "first=2&turn=4&" in url and 'hx-trigger="every 2s"' in page

    said += [views.Said("user", "ask 6"), views.Said("assistant", "answer 6")]
    r = await client.get(url)
    assert '<div hx-swap-oob="beforeend:#live-turns">' in r.text and 'id="turn-5"' in r.text
    assert "answer 5" not in r.text  # not sent again
    url = poll_url(r.text)
    assert "&turn=5&" in url

    whole = list(said)
    said.clear()
    r = await client.get(url)
    assert '<div id="live-turns" hx-swap-oob="true"></div>' in r.text
    assert "The transcript is empty or could not be read." in r.text
    url = poll_url(r.text)
    said.extend(whole)
    r = await client.get(url)
    assert r.text.count('id="turn-') == 4  # turns 2 to 5, once each
    assert "could not be read" not in r.text


async def test_a_compacted_sessions_whole_history_is_on_its_pages(
    hub: Hub, client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compacted twice, the second time while its card waits: every turn is
    still there, on the card page and the session's, a batch at a time; each
    compaction is a line in the turn it came after; and an old card from
    before both opens at its turn."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    session_id = str(uuid.uuid4())
    file = tmp_path / "claude" / "projects" / "-alpha" / f"{session_id}.jsonl"
    hub.store.set_session_id("alpha", session_id)
    t = Transcript(file, session_id)

    def turns(first: int, last: int) -> None:
        for n in range(first, last + 1):
            t.add("user", f"ask {n}.")
            t.add("assistant", f"answer {n}.")

    turns(1, 8)
    t.compact("Summary one.", kept=2)
    turns(9, 15)
    old = hub.store.add_card("alpha", Kind.REPLY, "answer 2.", hub.clock())
    hub.store.finish_card(old, CardState.ANSWERED, "ok", hub.clock())
    page = (await client.get("/projects/alpha")).text
    url = poll_url(page)
    assert "first=12&turn=14&steps=1&" in url
    t.compact("Summary two.", kept=1)

    # The poll adds the line to the last turn, and draws nothing again.
    r = await client.get(url)
    assert 'hx-swap-oob="beforeend:#turn-14"' in r.text and "Summary two." in r.text
    assert "answer 15." not in r.text and 'id="live-turns"' not in r.text
    assert (await client.get(poll_url(r.text))).status_code == 204

    hub.store.add_card("alpha", Kind.REPLY, "answer 15.", hub.clock())
    for address in ("/", "/projects/alpha"):
        page = (await client.get(address)).text
        assert "12 earlier turns" in page and "answer 13." in page and "answer 12." not in page
        assert page.count("answer 15.") == 1  # on its card alone, compacted since or not
        assert "You said: ask 15." in page
        assert page.count("conversation compacted</summary>") == 1

    shown = ""
    to = 12
    for left in (2, 0):
        batch = (await client.get(f"/fragments/turns/alpha?to={to}")).text
        assert (f"/fragments/turns/alpha?to={left}" in batch) == bool(left)
        assert ("earlier turn" in batch) == bool(left)
        shown = batch + shown
        to = left
    assert re.findall(r"answer (\d+)\.", shown) == [str(n) for n in range(1, 13)]
    assert re.findall(r'id="turn-(\d+)"', shown.split("earlier turns")[0]) == ["0", "1"]
    assert shown.count("Summary one.") == 1 and "Summary two." not in shown

    page = (await client.get(f"/projects/alpha?card={old}")).text
    assert 'class="turn marked-turn" id="turn-1"' in page and "1 earlier turn<" in page
    log = (await client.get("/fragments/log/alpha")).text
    assert "ask 12." in log and "answer 15." in log and "Summary" not in log


async def test_a_sessions_page_says_what_it_does_while_no_card_says_it(
    hub: Hub, client: httpx.AsyncClient
) -> None:
    hub.store.set_state("alpha", RunState.WORKING)
    hub.store.set_progress("alpha", "Waiting on the build.")
    page = (await client.get("/projects/alpha")).text
    assert "background work it started runs on" in page
    hub.store.set_state("alpha", RunState.ERROR)
    assert "It stopped with an error" in (await client.get("/projects/alpha")).text
    hub.store.set_state("alpha", RunState.IDLE)

    # A task whose card was closed with work not merged yet: off the
    # overview, so its page does not point there.
    make_repo(hub.project("alpha").path)
    name = await hub.start_task("alpha", "try an idea")
    await hub.drain()
    commit(hub.project(name).path, "idea.txt", "an idea\n")
    [card] = hub.store.open_cards(name)
    await client.post(f"/cards/{card.id}/close", headers=HX)
    page = (await client.get(f"/projects/{name}")).text
    assert "so it is off the overview" in page and "#row-" not in page


async def test_skip_on_a_sessions_page_goes_on_to_the_queue(
    hub: Hub, client: httpx.AsyncClient
) -> None:
    """Skip and "not now" put a card off for the queue's next, from a
    session's page too; closing it there stays on the session. The page's
    address says which it is."""
    for project in ("alpha", "beta"):
        await client.post(f"/projects/{project}/instruct", data={"text": "go"}, headers=HX)
    await hub.drain()
    [alpha] = hub.store.open_cards("alpha")
    [beta] = hub.store.open_cards("beta")
    r = await client.post(f"/cards/{alpha.id}/skip", headers=on_page("alpha"))
    assert r.headers["HX-Replace-Url"] == "/" and set(card_ids(r.text)) == {str(beta.id)}
    r = await client.post(f"/cards/{alpha.id}/close", headers=on_page("alpha"))
    assert r.headers["HX-Replace-Url"] == "/projects/alpha"
    assert card_ids(r.text) == [] and "Idle, with nothing waiting." in r.text
    # A focus begun from it keeps it, card or none.
    r = await client.post("/focus", data={"project": "alpha"}, headers=on_page("alpha"))
    assert r.headers["HX-Replace-Url"] == "/projects/alpha" and "staying on alpha" in r.text
    # From /projects/<name>/card, the card page, the queue goes on.
    card_page = {**HX, "HX-Current-URL": "http://127.0.0.1:8765/projects/beta/card"}
    hub.clear_focus()
    r = await client.post(f"/cards/{beta.id}/close", headers=card_page)
    assert r.headers["HX-Replace-Url"] == "/"


async def test_a_focus_block_from_a_row_to_its_batch(hub: Hub, client: httpx.AsyncClient) -> None:
    """Started from an overview row, it opens the row's session, which offers
    a box and says what else is there; what came meanwhile is named at its
    end, on the overview and in the bar, until you put it away."""
    on_overview = {**HX, "HX-Current-URL": "http://127.0.0.1:8765/overview"}
    assert 'class="link row-focus"' in status_of((await client.get("/overview")).text, "alpha")
    r = await client.post("/focus", data={"project": "alpha"}, headers=on_overview)
    assert r.headers["HX-Redirect"] == "/projects/alpha"
    page = (await client.get("/overview")).text
    assert 'class="link row-focus"' not in page  # not while one runs

    page = (await client.get("/projects/alpha")).text
    assert "Nothing else here needs you." in page and "What's next here?" in page
    assert 'data-src="/projects/alpha/changes"' in page  # its changes, beside it
    came = hub.store.add_card("beta", Kind.REPLY, "Done.", hub.clock())
    assert "Nothing else here needs you." in (await client.get("/projects/alpha")).text

    # The bar's notes bring the bar's word on the focus, on a session's page.
    r = await client.get("/fragments/timers", headers=on_page("alpha"))
    assert 'id="block" class="block" hx-swap-oob="true"' in r.text
    assert "staying on alpha until" in r.text and "came in" not in r.text
    r = await client.post("/focus/leave", headers=on_overview)
    assert "<strong>While you were on alpha</strong>" in r.text
    assert r.text.count('<a href="/projects/beta/card">') == 1
    r = await client.get("/fragments/timers", headers=on_page("alpha"))
    assert "Focus on alpha over · 1 came in" in r.text and "focus 90 min" in r.text
    r = await client.post("/focus/extend", headers=on_page("alpha"))
    assert "staying on alpha until" in r.text and hub.focus() is not None
    hub.clear_focus()
    r = await client.post("/focus/seen", headers={**on_page("alpha"), "HX-Target": "timer-notes"})
    assert "came in" not in r.text
    assert "While you were on" not in (await client.get("/overview")).text
    assert [c.id for c in hub.queue()] == [came]


async def test_the_box_for_what_comes_next_keeps_its_send(
    hub: Hub, agent: ScriptedAgent, client: httpx.AsyncClient
) -> None:
    """An answer that swaps the bar out of band draws the box's Send in its
    form, not out of band too, which would take it out of the form."""
    hub.send("alpha", "a")
    await hub.drain()
    card = hub.next_card("alpha")
    assert card is not None
    release = asyncio.Event()
    agent.then(waits(release))
    r = await client.post(
        f"/cards/{card.id}/reply", data={"text": "go on"}, headers=on_page("alpha")
    )
    assert "What's next here?" in r.text and 'id="bar"' in r.text
    [send] = re.findall(r'<button type="submit" id="send-alpha"[^>]*>', r.text)
    assert "hx-swap-oob" not in send
    release.set()
    await hub.drain()


async def test_a_reminder_breaks_through_a_focus_and_the_agents_word_waits(
    hub: Hub, client: httpx.AsyncClient
) -> None:
    now = hub.clock()
    for text, wake in (("Call the lab", False), ("Weekly read", True)):
        timer = hub.store.add_timer(now, now, text, wake)
        hub.store.set_timer_notice(timer, text, now)
    hub.set_focus("alpha")
    notes = (await client.get("/fragments/timers")).text
    assert "Call the lab" in notes and "Weekly read" not in notes
    hub.clear_focus()
    assert "Weekly read" in (await client.get("/fragments/timers")).text


async def test_what_a_session_at_work_offers_is_counted_in_a_block(
    hub: Hub, agent: ScriptedAgent, client: httpx.AsyncClient
) -> None:
    make_repo(hub.project("alpha").path)
    release = asyncio.Event()
    agent.then(waits(release))
    hub.send("alpha", "go")
    said = {"text": "then the tests"}
    await client.post("/projects/alpha/instruct", data=said, headers=on_page("alpha"))

    def used() -> list[str]:
        return [e.payload["kind"] for e in hub.store.events_of("offer_used")]

    assert used() == []  # no block runs
    hub.set_focus("alpha")
    r = await client.post("/projects/alpha/instruct", data=said, headers=on_page("alpha"))
    assert "What's next here?" in r.text  # its box again, as the page has it
    held = (await client.get("/fragments/meanwhile/alpha")).text
    assert held.count("Queued for when its turn ends: then the tests") == 2
    await client.get("/projects/alpha/changes", headers=on_page("alpha"))
    r = await client.post("/projects/alpha/tasks", data=said, headers=on_page("alpha"))
    assert "Started alpha-" in r.text and "HX-Refresh" not in r.headers  # the page stays
    assert used() == ["queue", "changes", "task"]
    # From the overview, the same box counts as no offer.
    await client.post("/projects/alpha/instruct", data=said, headers=HX)
    assert len(used()) == 3
    release.set()
    await hub.drain()


class _InstalledNow(cli.Watch):
    """The installed `claude` as a test sets it, with no PATH or process."""

    def __init__(self, choice: cli.Choice) -> None:
        super().__init__(choice, find=lambda: None)
        self.now = choice.installed

    def installed(self) -> cli.Cli | None:
        return self.now


async def test_the_bar_warns_of_a_newer_claude_code_and_offers_the_restart(hub: Hub) -> None:
    """Claude Code updated in a terminal after the hub chose the bundled one:
    the bar says so, what to do in its tooltip, and "restart Usher" where
    "update" can restart it."""
    chosen = cli.Cli("bundled", Path("/sdk/_bundled/claude"), "2.1.357")
    choice = cli.Choice(chosen, cli.Cli("installed", Path("/bin/claude"), "2.1.353"), chosen)
    watch = _InstalledNow(choice)
    updates = Updates(commit="a" * 40, supervisor=1)  # offered; never asked here
    app = create_app(hub, updates=updates, claude=watch)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765"
    ) as client:
        page = (await client.get("/overview")).text
        assert 'id="claude-box" hx-preserve="true"' in page
        assert 'hx-get="/fragments/claude?v=" hx-trigger="load, every 60s"' in page
        quiet = (await client.get("/fragments/claude")).text
        assert "update-note" not in quiet and "restart Usher" not in quiet

        watch.now = cli.Cli("installed", Path("/bin/claude"), "2.1.360")
        shown = (await client.get("/fragments/claude")).text
        assert '<span class="long">Claude Code 2.1.360 not in use</span>' in shown
        assert "but Usher&#39;s sessions run 2.1.357" in shown  # its tooltip
        assert (
            'hx-post="/update" hx-target="#update"' in shown and ">restart Usher</button>" in shown
        )
        version = shown.split("/fragments/claude?v=", 1)[1].split('"', 1)[0]
        same = await client.get("/fragments/claude", params={"v": version})
        assert same.status_code == 204

    # A hub with no supervisor says what to do, with no button.
    app = create_app(hub, claude=watch)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765"
    ) as client:
        shown = (await client.get("/fragments/claude")).text
        assert "Claude Code 2.1.360 not in use" in shown and "restart Usher" not in shown


async def test_a_bar_with_no_claude_watch_has_no_box(client: httpx.AsyncClient) -> None:
    assert 'id="claude-box"' not in (await client.get("/overview")).text
