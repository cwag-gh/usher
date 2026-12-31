"""What the overview's script does in a real browser: headless Chrome, driven
over its DevTools pipe, on the app served from a thread. Skipped where Chrome
is not installed (or set USHER_CHROME to it)."""

from __future__ import annotations

import asyncio
import json
import os
import select
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Coroutine, Iterator
from pathlib import Path
from typing import Any, cast

import pytest
import uvicorn

from usher import views
from usher.cards import Action, CardState, Kind
from usher.config import ProjectConfig
from usher.db import Store
from usher.hub import Hub, HubError
from usher.update import Updates
from usher.usher_agent import CHAT_PAGE, UsherAgent
from usher.web import create_app

from conftest import Clock, ScriptedAgent, asks, card_row, make_repo, reading, until, waits

MAC_CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"


def find_chrome() -> str | None:
    named = os.environ.get("USHER_CHROME")
    if named:
        return named
    for name in ("google-chrome", "chromium", "chromium-browser", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    return MAC_CHROME if Path(MAC_CHROME).exists() else None


CHROME = find_chrome()
pytestmark = pytest.mark.skipif(CHROME is None, reason="Chrome is not installed")


class Chrome:
    """Headless Chrome, spoken to over --remote-debugging-pipe: it reads
    commands on its fd 3 and answers on its fd 4, each a JSON message ended
    by a NUL."""

    def __init__(self, path: str, profile: Path) -> None:
        theirs_in, self._out = os.pipe()
        self._in, theirs_out = os.pipe()
        args = [
            "--headless=new",
            "--remote-debugging-pipe",
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--window-size=1400,900",
            "about:blank",
        ]
        # A shell puts the pipes on fds 3 and 4, then becomes Chrome.
        script = f'exec "$0" "$@" 3<&{theirs_in} 4>&{theirs_out}'
        self._proc = subprocess.Popen(
            ["/bin/sh", "-c", script, path, *args],
            pass_fds=(theirs_in, theirs_out),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        os.close(theirs_in)
        os.close(theirs_out)
        self._buffer = b""
        self._last = 0

    def send(self, method: str, params: dict[str, Any] | None = None, session: str = "") -> Any:
        self._last += 1
        message: dict[str, Any] = {"id": self._last, "method": method, "params": params or {}}
        if session:
            message["sessionId"] = session
        data = json.dumps(message).encode() + b"\0"
        while data:
            data = data[os.write(self._out, data) :]
        while True:
            reply = self._read()
            if reply.get("id") == self._last:
                if "error" in reply:
                    raise RuntimeError(f"{method}: {reply['error']}")
                return reply["result"]

    def _read(self, timeout: float = 15.0) -> dict[str, Any]:
        while b"\0" not in self._buffer:
            ready, _, _ = select.select([self._in], [], [], timeout)
            if not ready:
                raise TimeoutError("Chrome did not answer")
            chunk = os.read(self._in, 1 << 16)
            if not chunk:
                raise RuntimeError("Chrome went away")
            self._buffer += chunk
        message, self._buffer = self._buffer.split(b"\0", 1)
        return cast("dict[str, Any]", json.loads(message))

    def open(self, url: str, platform: str = "") -> Page:
        """A new tab, once `url` has loaded in it; its `navigator.platform` is
        `platform` if given, such as "MacIntel", on this page and the next."""
        target = self.send("Target.createTarget", {"url": "about:blank"})["targetId"]
        attached = self.send("Target.attachToTarget", {"targetId": target, "flatten": True})
        page = Page(self, str(attached["sessionId"]))
        if platform:
            agent = self.send("Browser.getVersion")["userAgent"]
            params = {"userAgent": agent, "platform": platform}
            self.send("Emulation.setUserAgentOverride", params, page.session)
        self.send("Page.navigate", {"url": url}, page.session)
        page.until(f"location.href === {json.dumps(url)} && document.readyState === 'complete'")
        return page

    def close(self) -> None:
        self._proc.terminate()
        try:
            self._proc.wait(5)
        except subprocess.TimeoutExpired:
            self._proc.kill()
        os.close(self._in)
        os.close(self._out)


class Page:
    def __init__(self, chrome: Chrome, session: str) -> None:
        self._chrome = chrome
        self.session = session

    def eval(self, expression: str) -> Any:
        params = {"expression": expression, "returnByValue": True, "awaitPromise": True}
        found = self._chrome.send("Runtime.evaluate", params, self.session)
        if "exceptionDetails" in found:
            raise AssertionError(f"{expression}: {found['exceptionDetails']}")
        return found["result"].get("value")

    def until(self, expression: str, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while True:
            try:
                if self.eval(expression):
                    return
            except RuntimeError:  # between pages while one loads
                pass
            if time.monotonic() > deadline:
                raise AssertionError(f"Never true: {expression}")
            time.sleep(0.05)

    def settle(self) -> None:
        """Let the page draw, and its scroll events run."""
        self.eval("new Promise((done) => requestAnimationFrame(() => setTimeout(done, 50)))")

    def press_up(self, modifiers: int) -> None:
        """↑ pressed with `modifiers` (CTRL, CMD), as `press` does."""
        self.press("ArrowUp", 38, modifiers)

    def press(self, key: str, keycode: int, modifiers: int = 0, code: str = "") -> None:
        """A key pressed with `modifiers` (ALT, CTRL, CMD) as the keyboard
        would, on whatever has the focus: `key` is what it means, `keycode`
        its virtual key code, `code` its place if not named as `key`.
        `window.taken` then says whether the page took it (called
        preventDefault), as seen by a listener after the page's."""
        self.eval(
            "window.taken = undefined; window.addEventListener('keydown', "
            "(e) => { window.taken = e.defaultPrevented; }, { once: true })"
        )
        pressed = {"key": key, "code": code or key, "windowsVirtualKeyCode": keycode}
        for kind in ("rawKeyDown", "keyUp"):
            params = {"type": kind, "modifiers": modifiers, **pressed}
            self._chrome.send("Input.dispatchKeyEvent", params, self.session)

    def drag(self, start: tuple[float, float], end: tuple[float, float]) -> None:
        """The left button pressed at `start`, moved to `end` in a few steps
        and let go there, as a mouse would."""
        (x0, y0), (x1, y1) = start, end
        steps = [(x0 + (x1 - x0) * i / 5, y0 + (y1 - y0) * i / 5) for i in range(1, 6)]
        moves = [("mouseMoved", point, 1) for point in steps]
        for kind, (x, y), buttons in [
            ("mousePressed", start, 1),
            *moves,
            ("mouseReleased", end, 0),
        ]:
            params = {"type": kind, "x": x, "y": y, "button": "left", "buttons": buttons}
            self._chrome.send("Input.dispatchMouseEvent", {**params, "clickCount": 1}, self.session)


ALT, CTRL, CMD, SHIFT = 1, 2, 4, 8  # Input.dispatchKeyEvent's modifiers


@pytest.fixture(scope="module")
def chrome(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Chrome]:
    assert CHROME is not None
    browser = Chrome(CHROME, tmp_path_factory.mktemp("chrome"))
    yield browser
    browser.close()


class Served:
    """The app on a port of its own, its event loop in a thread. `call` runs
    a function on that loop, as everything touching the hub must."""

    def __init__(self, hub: Hub, updates: Updates | None = None) -> None:
        app = create_app(hub, updates=updates)
        self.usher = cast("UsherAgent", app.state.usher)
        self._sock = socket.socket()
        self._sock.bind(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self._sock.getsockname()[1]}"
        config = uvicorn.Config(app, log_level="warning", lifespan="on")
        self._server = uvicorn.Server(config)
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 10
        while not self._server.started:
            if time.monotonic() > deadline or not self._thread.is_alive():
                raise RuntimeError("The app did not start")
            time.sleep(0.02)

    def _run(self) -> None:
        self._loop.run_until_complete(self._server.serve(sockets=[self._sock]))

    def call[T](self, fn: Callable[[], T]) -> T:
        async def run() -> T:
            return fn()

        return asyncio.run_coroutine_threadsafe(run(), self._loop).result(5)

    def wait[T](self, coro: Coroutine[Any, Any, T]) -> T:
        """Run a coroutine on the app's loop, such as starting a task."""
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(10)

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(10)
        self._sock.close()


@pytest.fixture
def served(hub: Hub) -> Iterator[Served]:
    s = Served(hub)
    yield s
    s.stop()


LOG = "document.getElementById('usher-log')"
AT_FOOT = f"{LOG}.scrollHeight - {LOG}.scrollTop - {LOG}.clientHeight <= 2"
SCROLL_TOP = f"{LOG}.scrollTop"
JUMP = "document.getElementById('usher-jump')"
# What the 2-second poll does once the chat changed, without the wait for it.
POLL = "htmx.ajax('GET', '/fragments/usher', { target: '#usher-log', swap: 'outerHTML' })"


def shows(text: str) -> str:
    return f"document.getElementById('usher-log').textContent.includes({json.dumps(text)})"


def test_the_usher_chat_follows_new_messages_unless_you_read_further_up(
    hub: Hub, served: Served, chrome: Chrome
) -> None:
    def say(role: str, text: str) -> None:
        def add() -> None:
            hub.store.add_chat(served.usher.chat(), role, text, hub.clock())

        served.call(add)

    for i in range(30):
        say("you" if i % 2 == 0 else "usher", f"Message {i}. " + "Some words to read. " * 25)
    page = chrome.open(f"{served.url}/overview")

    # It opens at the latest message, with no button, and the top edge marked:
    # earlier messages are out of sight above.
    edge = "document.querySelector('.usher-chat').classList.contains('scrolled')"
    page.settle()
    assert page.eval(f"{LOG}.scrollHeight > {LOG}.clientHeight + 500")  # it has a way to scroll
    assert page.eval(AT_FOOT)
    assert page.eval(f"{JUMP}.hidden")
    assert page.eval(edge)

    # At the foot, it follows a new message.
    say("usher", "The newest, while you follow.")
    page.eval(POLL)
    page.until(shows("The newest, while you follow."))
    page.settle()
    assert page.eval(AT_FOOT)

    # Scrolled up to read, you stay where you are, and the button shows,
    # marked once something new has come below.
    page.eval(f"{SCROLL_TOP} = 300")
    page.settle()
    assert page.eval(f"!{JUMP}.hidden && !{JUMP}.classList.contains('new')")
    say("usher", "Something new while you read.")
    page.eval(POLL)
    page.until(shows("Something new while you read."))
    page.settle()
    assert page.eval(SCROLL_TOP) == 300
    assert page.eval(f"!{JUMP}.hidden && {JUMP}.classList.contains('new')")

    # The button goes to the latest, and goes.
    page.eval(f"{JUMP}.click()")
    page.settle()
    assert page.eval(AT_FOOT)
    assert page.eval(f"{JUMP}.hidden")

    # A message of yours, sent while reading further up, follows again to its
    # answer (here, that this hub has no usher agent). At the very top, the
    # edge is not marked: nothing is above.
    page.eval(f"{SCROLL_TOP} = 0")
    page.settle()
    assert not page.eval(edge)
    page.eval("document.querySelector('.usher-say textarea').value = 'brief me'")
    page.eval("htmx.trigger(document.querySelector('.usher-say'), 'submit')")
    page.until(shows("brief me"))
    page.settle()
    assert page.eval(AT_FOOT)
    assert page.eval(f"{JUMP}.hidden")
    deadline = time.monotonic() + 5
    while served.call(lambda: served.usher.busy) and time.monotonic() < deadline:
        time.sleep(0.02)
    page.eval(POLL)
    page.until(shows("This hub has no usher agent."))
    page.settle()
    assert page.eval(AT_FOOT)


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_sub_and_sup_push_no_lines_apart(
    hub: Hub, served: Served, chrome: Chrome, scheme: str
) -> None:
    """A paragraph is as tall with them as without, in the usher agent's chat."""
    words = (
        "Some words to read Kt and x2, ",
        "Some words to read K<sub>t</sub> and x<sup>2</sup>, ",
    )
    texts = [w * 12 for w in words]

    def add() -> None:
        for text in texts:
            hub.store.add_chat(served.usher.chat(), "usher", text, hub.clock())

    served.call(add)
    page = chrome.open(f"{served.url}/overview")
    features = [{"name": "prefers-color-scheme", "value": scheme}]
    chrome.send("Emulation.setEmulatedMedia", {"features": features}, page.session)
    page.settle()
    assert page.eval(f"{LOG}.querySelectorAll('sub, sup').length") == 24
    # Each line's height: the distance between the tops of its text's lines.
    gaps = page.eval(
        f"""[...{LOG}.querySelectorAll('.markdown p')].map((p) => {{
          const range = document.createRange();
          const tops = new Set();
          for (const node of p.childNodes) {{
            if (node.nodeType !== Node.TEXT_NODE) continue;
            range.selectNodeContents(node);
            for (const box of range.getClientRects()) tops.add(Math.round(box.top * 10) / 10);
          }}
          const sorted = [...tops].sort((a, b) => a - b);
          return sorted.slice(1).map((top, i) => Math.round(top - sorted[i]));
        }})"""
    )
    plain, drawn = gaps
    assert len(plain) >= 2 and len(drawn) >= 2
    assert max(drawn) <= max(plain) and min(drawn) >= min(plain)


def test_earlier_messages_load_above_and_keep_your_place(
    hub: Hub, served: Served, chrome: Chrome
) -> None:
    """The chat shows its latest rows; "Earlier messages" at its top loads
    the ones before, and what you were reading stays where it was."""

    def fill() -> None:
        for i in range(CHAT_PAGE + 10):
            text = f"Line {i}. " + "Some words to read. " * 12
            hub.store.add_chat(served.usher.chat(), "usher", text, hub.clock())

    served.call(fill)
    page = chrome.open(f"{served.url}/overview")
    page.settle()
    assert not page.eval(shows("Line 9."))
    assert page.eval(shows(f"Line {CHAT_PAGE + 9}."))
    page.eval(f"{SCROLL_TOP} = 0")
    page.settle()
    first = "document.querySelector('#usher-log .said.agent')"
    before = page.eval(f"{first}.getBoundingClientRect().top")
    shown = page.eval(f"{first}.textContent.trim().split('.')[0]")
    assert shown == "Line 10"
    page.eval("document.querySelector('#usher-log .earlier').click()")
    page.until(shows("Line 0."))
    page.settle()
    # Line 10 is where it was; the ten before it are above, out of sight.
    agents = "[...document.querySelectorAll('#usher-log .said.agent')]"
    line = f"{agents}.find((e) => e.textContent.includes('Line 10.'))"
    assert abs(page.eval(f"{line}.getBoundingClientRect().top") - before) < 2
    assert page.eval(f"{SCROLL_TOP} > 0")
    assert not page.eval("document.querySelector('#usher-log .earlier')")  # nothing before
    assert page.eval(f"{LOG}.getAttribute('hx-get').includes('start=')")  # its poll asks from there


def test_bring_back_now_in_an_open_row(hub: Hub, served: Served, chrome: Chrome) -> None:
    def set_aside() -> int:
        card = hub.store.add_card("beta", Kind.REPLY, "Done.", hub.clock())
        hub.snooze(card, 60)
        return card

    card = served.call(set_aside)
    page = chrome.open(f"{served.url}/overview")
    page.eval("document.querySelector('[data-name=beta] .more-toggle').click()")
    button = "document.querySelector('#aside-beta button')"
    page.until(f"{button} && {button}.offsetParent !== null")  # shown in the open row
    assert "set aside · back at" in page.eval("document.getElementById('aside-beta').textContent")
    page.eval(f"{button}.click()")
    page.until(f"!{button}")
    assert served.call(lambda: [c.id for c in hub.queue()]) == [card]
    assert (
        page.eval("document.querySelector('[data-name=beta] .row-status').dataset.status")
        == "waiting"
    )


def row(name: str) -> str:
    return f"document.querySelector('.row[data-name=\"{name}\"]')"


def test_a_row_the_poll_no_longer_sends_leaves_the_page(
    hub: Hub, served: Served, chrome: Chrome
) -> None:
    """A task closed from its card: the 2-second poll stops sending its row,
    and the page takes it off, without a reload; the repo's own row and its
    other task stay, grouped by repo under the repo's colour. A row being
    written in stays, and so does the page, which a new row would reload."""
    make_repo(hub.project("alpha").path)
    task = served.wait(hub.start_task("alpha", "fix the login bug"))
    other = served.wait(hub.start_task("alpha", "write the docs"))
    served.wait(hub.drain())
    page = chrome.open(f"{served.url}/overview")
    page.eval("document.querySelector('#view-group button[data-group=repo]').click()")
    page.eval("window.notReloaded = true")
    assert page.eval(f"!!{row('alpha')} && !!{row(task)} && !!{row(other)}")

    [card] = served.call(lambda: hub.store.open_cards(task))
    served.call(lambda: hub.act(card.id, Action.CLOSE))
    page.until(f"!{row(task)}", timeout=6)
    assert page.eval(f"!!{row('alpha')} && !!{row(other)} && window.notReloaded")
    swatch = "document.querySelector('.group-head .swatch').style.getPropertyValue('--hue')"
    assert page.eval(swatch) == str(views.PROJECT_HUES[0])

    # Words in the other task's box: its card closed, its row stays, and the
    # page is not reloaded for the new task's row the poll now sends.
    page.eval(f"{row(other)}.querySelector('textarea').value = 'and the README'")
    poller = "document.getElementById('poller').getAttribute('hx-get')"
    before = page.eval(poller)
    [card] = served.call(lambda: hub.store.open_cards(other))
    served.call(lambda: hub.act(card.id, Action.CLOSE))
    third = served.wait(hub.start_task("alpha", "tidy the logs"))
    page.until(f"{poller} !== {json.dumps(before)}", timeout=6)
    page.settle()
    assert page.eval(f"!!{row(other)} && !{row(third)} && window.notReloaded")


# ---- The overview's rows, grouped and sorted ----

# Sets the overview's view as its bar does: the grouping, then the sort, then
# the sort's direction (a click on the sort in use turns it).
SET_VIEW = """((group, sort, dir) => {
  const aside = document.querySelector('.overview .tasks');
  aside.querySelector(`#view-group button[data-group="${group}"]`).click();
  const button = aside.querySelector(`#view-sort button[data-sort="${sort}"]`);
  if (aside.dataset.sort !== sort) button.click();
  if (aside.dataset.dir !== dir) button.click();
  return [aside.dataset.group, aside.dataset.sort, aside.dataset.dir];
})"""

# What the overview shows: each group's key (none when not grouped) and the
# names of its rows, in order.
SHOWN = """[...document.getElementById('row-list').children]
  .filter((e) => e.matches('.group, .rows'))
  .map((e) => [
    e.querySelector('.group-head')?.dataset.fold ?? null,
    [...e.querySelectorAll('.row')].map((r) => r.dataset.name),
  ])"""


def set_view(page: Page, group: str, sort: str, way: str) -> None:
    args = ", ".join(json.dumps(a) for a in (group, sort, way))
    assert page.eval(f"{SET_VIEW}({args})") == [group, sort, way]


def shown(page: Page) -> list[tuple[str | None, list[str]]]:
    return [(key, names) for key, names in page.eval(SHOWN)]


# Rows made in the page for every grouping and sort, mixed so that each sort
# gives an order of its own. What waits on you (bee, cat, ant) is in the
# queue's order under the need sort alone, and bee and ant tie on weight with
# their names the other way round from their places, so a tie is seen to go
# by the queue. A place is where the row's first card is in the queue (None:
# it has none); started and active are times (None: it has no such time).
KEYS = ("name", "status", "weight", "place", "started", "active", "repo", "main")
ROWS: list[dict[str, Any]] = [
    dict(zip(KEYS, r, strict=True))
    for r in (
        ("owl", "error", 1, 0, 100, 500, "x", True),
        ("bee", "waiting", 2, 1, 300, 200, "x", False),
        ("cat", "waiting", 1, 2, 50, 400, "y", True),
        ("ant", "waiting", 2, 3, 200, 100, "x", False),
        ("elk", "working", 2, None, 400, 600, "y", False),
        ("fox", "idle", 1, None, None, 300, "y", False),
        ("gnu", "idle", 3, None, 250, None, "x", False),
    )
]
REPO_ORDER = {"x": 0, "y": 1}

# Puts ROWS in the overview in place of its own, with the poll stopped so
# nothing the hub says draws over them.
MAKE_ROWS = """((rows, repoOrder) => {
  document.getElementById('poller').remove();
  const list = document.getElementById('row-list');
  const like = list.querySelector('.row');
  const box = document.createElement('div');
  box.className = 'rows';
  for (const d of rows) {
    const row = like.cloneNode(true);
    row.dataset.name = d.name;
    const s = row.querySelector('.row-status');
    s.id = `status-${d.name}`;
    const put = { status: d.status, weight: d.weight, repo: d.repo, repoOrder: repoOrder[d.repo],
                  place: d.place ?? '', started: d.started ?? '', active: d.active ?? '' };
    for (const [k, v] of Object.entries(put)) s.dataset[k] = v;
    if (d.main) s.dataset.main = ''; else delete s.dataset.main;
    box.appendChild(row);
  }
  list.replaceChildren(box);
})"""

# Each sort and direction, and the order it puts ROWS in when not grouped.
# need: errors, then what waits in queue order, then working, then idle, a tie
# by weight. started and last active: a row with no such time last, either
# way. weight: highest first, a tie in queue order, rows with no card after.
SORTED: dict[tuple[str, str], list[str]] = {
    ("need", "down"): ["owl", "bee", "cat", "ant", "elk", "gnu", "fox"],
    ("started", "down"): ["cat", "owl", "ant", "gnu", "bee", "elk", "fox"],
    ("started", "up"): ["elk", "bee", "gnu", "ant", "owl", "cat", "fox"],
    ("active", "down"): ["elk", "owl", "cat", "fox", "bee", "ant", "gnu"],
    ("active", "up"): ["ant", "bee", "fox", "cat", "owl", "elk", "gnu"],
    ("weight", "down"): ["gnu", "bee", "ant", "elk", "owl", "cat", "fox"],
}

# Each grouping's groups, in their own order whatever the sort, and who is in
# each. Grouped by repo, the repo's own row leads, and its tasks follow the sort.
GROUPS: dict[str, list[tuple[str | None, set[str]]]] = {
    "none": [(None, {r["name"] for r in ROWS})],
    "need": [
        (f"need:{s}", {r["name"] for r in ROWS if r["status"] == s})
        for s in ("error", "waiting", "working", "idle")
    ],
    "repo": [(f"repo:{p}", {r["name"] for r in ROWS if r["repo"] == p}) for p in ("x", "y")],
    "weight": [(f"weight:{w}", {r["name"] for r in ROWS if r["weight"] == w}) for w in (3, 2, 1)],
}


def expected(group: str, sort: tuple[str, str]) -> list[tuple[str | None, list[str]]]:
    """Each group in its own order, its rows in the sort's order; grouped by
    repo, the repo's own row first."""
    main = {r["name"] for r in ROWS if r["main"]}
    groups: list[tuple[str | None, list[str]]] = []
    for key, names in GROUPS[group]:
        order = [n for n in SORTED[sort] if n in names]
        if group == "repo":
            order.sort(key=lambda n: n not in main)  # stable: the rest keep the sort's order
        groups.append((key, order))
    return groups


def test_the_sort_holds_within_each_group(served: Served, chrome: Chrome) -> None:
    page = chrome.open(f"{served.url}/overview")
    page.eval(f"{MAKE_ROWS}({json.dumps(ROWS)}, {json.dumps(REPO_ORDER)})")
    weight = {r["name"]: r["weight"] for r in ROWS}

    # Every grouping with every sort and direction; any that is wrong is named.
    wrong: dict[tuple[str, str, str], list[tuple[str | None, list[str]]]] = {}
    for group in GROUPS:
        for sort in SORTED:
            set_view(page, group, *sort)
            if shown(page) != expected(group, sort):
                wrong[(group, *sort)] = shown(page)
    assert not wrong, f"wrong for {sorted(wrong)}: {wrong}"

    # The case the user saw: grouped by need and sorted by weight, what waits on
    # you went 2, 1, 2, in the order its cards come up (bee, cat, ant).
    set_view(page, "need", "weight", "down")
    waiting = dict(shown(page))["need:waiting"]
    assert waiting == ["bee", "ant", "cat"]
    assert [weight[n] for n in waiting] == [2, 2, 1]


@pytest.fixture
def three(tmp_path: Path, agent: ScriptedAgent) -> Iterator[Hub]:
    """A hub with the three projects of the user's report: webapp and its review
    task at weight 2, notes-app at 1."""
    configs: list[ProjectConfig] = []
    for name, weight in (("webapp", 2), ("notes-app", 1), ("webapp-review", 2)):
        path = tmp_path / name
        path.mkdir()
        configs.append(ProjectConfig(name=name, path=path, model="test-model", weight=weight))
    store = Store.open(tmp_path / "three.db")
    store.sync_projects(configs)
    hub = Hub(store, agent, [c.name for c in configs], clock=Clock())
    hub.recover()
    yield hub
    store.close()


def test_what_waits_on_you_sorted_by_weight(three: Hub, chrome: Chrome) -> None:
    # A card each; the review's is skipped, so the queue is webapp's,
    # notes-app's, then the review's: weights 2, 1, 2.
    cards = {
        name: three.store.add_card(name, Kind.REPLY, "Done.", three.clock())
        for name in ("webapp", "notes-app", "webapp-review")
    }
    three.act(cards["webapp-review"], Action.SKIP)
    assert [c.project for c in three.queue()] == ["webapp", "notes-app", "webapp-review"]

    served = Served(three)
    try:
        page = chrome.open(f"{served.url}/overview")
        set_view(page, "need", "weight", "down")
        assert dict(shown(page))["need:waiting"] == ["webapp", "webapp-review", "notes-app"]
        # Sorted by need, they are in the queue's order.
        set_view(page, "need", "need", "down")
        assert dict(shown(page))["need:waiting"] == ["webapp", "notes-app", "webapp-review"]
    finally:
        served.stop()


def test_a_row_moves_to_its_group_when_its_state_changes(
    hub: Hub, served: Served, agent: ScriptedAgent, chrome: Chrome
) -> None:
    """The user's case: grouped by need and sorted by weight, a row whose turn
    ended stayed under "Working". An open row, or the focus on a row's ⋯ (where
    a click to close it leaves it), held the order for good. The next poll
    moves the row now, and the focus stays where it was."""
    release = asyncio.Event()
    agent.then(waits(release))
    served.call(lambda: hub.send("beta", "fix it"))
    page = chrome.open(f"{served.url}/overview")
    set_view(page, "need", "weight", "down")
    group = f"{row('beta')}.closest('.group').dataset.key"
    page.until(f"{group} === 'working'")
    page.eval(f"{row('alpha')}.querySelector('.more-toggle').click()")
    toggle = f"{row('beta')}.querySelector('.more-toggle')"
    page.eval(f"{toggle}.focus()")

    served.call(release.set)
    page.until(f"{group} === 'waiting'", timeout=6)
    assert shown(page) == [("need:waiting", ["beta"]), ("need:idle", ["alpha"])]
    assert page.eval(f"document.activeElement === {toggle}")
    assert page.eval(f"{row('alpha')}.classList.contains('open')")


# Sets data on rows' statuses, as a poll swapping them in would.
PUT = """((rows) => {
  for (const [name, data] of Object.entries(rows)) {
    Object.assign(document.getElementById(`status-${name}`).dataset, data);
  }
})"""
# What the 2-second poll does once it has swapped the statuses in.
POLLED = (
    "document.dispatchEvent(new CustomEvent('htmx:afterRequest', "
    "{ detail: { requestConfig: { path: '/fragments/overview' } } }))"
)
# elk, working in ROWS, gets a card: first in the queue, the rest after it.
WORKING = {"elk": {"status": "working", "place": "", "active": "600"}}
WAITING = {
    "elk": {"status": "waiting", "place": "1", "active": "700"},
    "bee": {"place": "2"},
    "cat": {"place": "3"},
    "ant": {"place": "4"},
}
QUEUED = {"bee": {"place": "1"}, "cat": {"place": "2"}, "ant": {"place": "3"}}


def poll(page: Page, rows: dict[str, dict[str, str]]) -> None:
    page.eval(f"{PUT}({json.dumps(rows)})")
    page.eval(POLLED)
    page.settle()


def test_every_view_follows_a_change_of_state(served: Served, chrome: Chrome) -> None:
    """In every grouping and sort, a row that turns from working to waiting is
    put where a fresh drawing of the same rows puts it, with another row open
    and the focus on a third row's ⋯, which keeps it. Only something being
    written in a row holds the order, until the cursor leaves it."""
    page = chrome.open(f"{served.url}/overview")
    page.eval(f"{MAKE_ROWS}({json.dumps(ROWS)}, {json.dumps(REPO_ORDER)})")
    toggle = f"{row('fox')}.querySelector('.more-toggle')"
    wrong: dict[tuple[str, str, str], list[tuple[str | None, list[str]]]] = {}
    for group in GROUPS:
        for sort in SORTED:
            page.eval(f"{PUT}({json.dumps({**WORKING, **QUEUED})})")
            set_view(page, group, *sort)  # drawn afresh
            page.eval(f"{row('owl')}.classList.add('open'); {toggle}.focus()")
            poll(page, WAITING)
            polled = shown(page)
            kept = page.eval(f"document.activeElement === {toggle}")
            set_view(page, group, *sort)
            moved = group != "need" or "elk" in dict(polled).get("need:waiting", [])
            if polled != shown(page) or not kept or not moved:
                wrong[(group, *sort)] = polled
            page.eval(f"{row('owl')}.classList.remove('open'); {toggle}.blur()")
    assert not wrong, f"wrong for {sorted(wrong)}: {wrong}"

    # Words in a row's box with the cursor in it hold the order, and the rows
    # move once the cursor leaves. An empty box with the cursor holds nothing,
    # and keeps the cursor.
    page.eval(f"{PUT}({json.dumps({**WORKING, **QUEUED})})")
    set_view(page, "need", "need", "down")
    page.eval(f"{row('cat')}.classList.add('open')")
    box = f"{row('cat')}.querySelector('textarea')"
    page.eval(f"{box}.focus(); {box}.value = 'half a thought'")
    before = shown(page)
    poll(page, WAITING)
    assert shown(page) == before
    page.eval(f"{box}.blur()")
    page.settle()
    assert "elk" in dict(shown(page))["need:waiting"]
    assert page.eval(f"{box}.value") == "half a thought"
    page.eval(f"{box}.value = ''; {box}.focus()")
    poll(page, {**WORKING, **QUEUED})
    assert dict(shown(page))["need:working"] == ["elk"]
    assert page.eval(f"document.activeElement === {box}")

    # So does a weight typed and not yet sent, which leaving the box would send.
    weight = f"{row('cat')}.querySelector('.weight input')"
    page.eval(f"{weight}.focus(); {weight}.value = '3'")
    before = shown(page)
    poll(page, WAITING)
    assert shown(page) == before


# A drag of a row's grip, as the browser starts it, then an event of the drag
# on what `selector` names; what is outlined to drop on after it.
DRAG = """((name) => {
  window.dragging = new DataTransfer();
  const grip = document.querySelector(`.row[data-name="${name}"] .grip`);
  const init = { bubbles: true, cancelable: true, dataTransfer: window.dragging };
  grip.dispatchEvent(new DragEvent('dragstart', init));
})"""
OVER = """((selector, kind) => {
  const init = { bubbles: true, cancelable: true, dataTransfer: window.dragging };
  document.querySelector(selector).dispatchEvent(new DragEvent(kind, init));
  const zone = document.querySelector('.drop-over');
  return zone ? zone.className : null;
})"""


def test_a_row_dragged_onto_another_weight(hub: Hub, served: Served, chrome: Chrome) -> None:
    """Over another row's words, the group it is in is the place to drop, as
    over its heading. Dropped, the row's weight box says the new weight as
    saved, so the page still reloads for a new row."""
    page = chrome.open(f"{served.url}/overview")
    set_view(page, "weight", "weight", "down")
    page.eval(f"{DRAG}('beta')")
    over = '.row[data-name="alpha"] h2'
    assert page.eval(f"{OVER}({json.dumps(over)}, 'dragover')") == "group drop-over"
    page.eval(f"{OVER}({json.dumps(over)}, 'drop')")
    page.eval(f"{OVER}({json.dumps(over)}, 'dragend')")
    page.until(f"{row('beta')}.closest('.group').dataset.weight === '1'")
    box = f"{row('beta')}.querySelector('.weight input')"
    assert page.eval(f"[{box}.value, {box}.defaultValue]") == ["1", "1"]
    page.until("document.querySelector('.drop-over') === null")
    assert served.call(lambda: hub.project("beta").weight) == 1


def test_a_row_the_address_names_opens_once(hub: Hub, served: Served, chrome: Chrome) -> None:
    """A link to a task opens its row; the address then loses the row's name,
    so a reload (for a new row, say) does not open it again."""
    page = chrome.open(f"{served.url}/overview")
    page.eval("location.hash = '#row-beta'")
    page.until(f"{row('beta')}.classList.contains('open')")
    assert page.eval("location.hash") == ""
    page.eval(f"{row('beta')}.querySelector('.more-toggle').click()")
    page.eval("location.reload()")
    page.until(f"document.readyState === 'complete' && !!{row('beta')}")
    page.settle()
    assert page.eval(f"!{row('beta')}.classList.contains('open')")


COMMIT = "document.querySelector('meta[name=usher-commit]').content"


def test_a_page_reloads_itself_for_an_update_unless_you_are_writing(
    hub: Hub, chrome: Chrome
) -> None:
    """Every response names the hub's commit, and a page drawn by an earlier
    one reloads itself, its open rows open again. Not while something on it
    is being written: the bar offers the reload instead."""
    updates = Updates(commit="aaa")
    served = Served(hub, updates)
    try:
        page = chrome.open(f"{served.url}/overview")
        page.eval(f"{row('beta')}.querySelector('.more-toggle').click()")
        page.until(f"{row('beta')}.classList.contains('open')")
        page.eval("window.drawn = 'before the update'")
        updates.commit = "bbb"  # as a new hub would answer
        page.until(f"{COMMIT} === 'bbb'", timeout=10)
        page.until(
            f"document.readyState === 'complete' && {row('beta')}.classList.contains('open')"
        )
        assert page.eval("window.drawn") is None  # a new page
        assert page.eval(f"{row('alpha')}.classList.contains('open')") is False

        page.eval("document.querySelector('.usher-say textarea').value = 'half a thought'")
        updates.commit = "ccc"
        time.sleep(2.5)  # a poll or two
        assert page.eval(COMMIT) == "bbb"  # held back
        page.eval("htmx.ajax('GET', '/fragments/update', { target: '#update', swap: 'outerHTML' })")
        page.until("document.getElementById('update').textContent.includes('updated · reload')")
        assert page.eval("document.querySelector('.usher-say textarea').value") == "half a thought"
    finally:
        served.stop()


def test_a_heading_that_changes_moves_no_rows(hub: Hub, served: Served, chrome: Chrome) -> None:
    """How long the oldest card has waited ticks over in its group's heading;
    the heading is drawn again where it is, and no row is moved."""
    served.call(lambda: hub.store.add_card("beta", Kind.REPLY, "Done.", hub.clock()))
    page = chrome.open(f"{served.url}/overview")
    set_view(page, "need", "need", "down")
    # Any row taken out of its group's box, or put in one, is counted.
    page.eval(
        "window.moved = 0; const seen = new MutationObserver((m) => { window.moved += m.length; });"
        "document.querySelectorAll('#row-list .rows').forEach((b) => seen.observe(b, "
        "{ childList: true }))"
    )
    page.eval(f"{row('beta')}.querySelector('.row-status').dataset.oldestAgo = '99 min'")
    page.eval("document.getElementById('row-list').dispatchEvent(new FocusEvent('focusout'))")
    head = "document.querySelector('.group-head[data-fold=\"need:waiting\"]').textContent"
    page.until(f"{head}.includes('the oldest 99 min')")
    page.settle()
    assert page.eval("window.moved") == 0


def test_brief_me_keeps_a_message_being_written(served: Served, chrome: Chrome) -> None:
    page = chrome.open(f"{served.url}/overview")
    box = "document.querySelector('.usher-say textarea')"
    page.eval(f"{box}.value = 'half a thought'")
    page.eval("document.querySelector('.usher-say button[hx-post=\"/usher/brief\"]').click()")
    page.until(shows("This hub has no usher agent."))  # its answer, an error here
    assert page.eval(f"{box}.value") == "half a thought"


# A screenshot pasted on the box to the usher agent, as the clipboard gives it.
PASTE_SHOT = """new Promise((done) => {
  const canvas = document.createElement("canvas");
  canvas.width = canvas.height = 8;
  canvas.getContext("2d").fillRect(0, 0, 8, 8);
  canvas.toBlob((blob) => {
    const clip = new DataTransfer();
    clip.items.add(new File([blob], "shot.png", { type: "image/png" }));
    const paste = new ClipboardEvent("paste", { clipboardData: clip, bubbles: true });
    document.querySelector(".usher-say textarea").dispatchEvent(paste);
    done();
  });
})"""


def test_an_image_pasted_in_the_usher_box_goes_with_the_message(
    served: Served, chrome: Chrome
) -> None:
    """Pasted on the box to the usher agent, an image shows under it. Sent,
    it shows with the message in the chat, and the box lets it go."""
    page = chrome.open(f"{served.url}/overview")
    form = "document.querySelector('.usher-say')"
    page.eval(PASTE_SHOT)
    page.until(f"{form}.querySelectorAll('.pasted img').length === 1")
    assert page.eval(f"{form}.querySelector('input[name=images]').files.length") == 1
    page.eval(f"{form}.querySelector('textarea').value = 'what is this?'")
    page.eval(f"htmx.trigger({form}, 'submit')")
    page.until(shows("what is this?"))
    sent = "document.querySelector('#usher-log .said.you img')"
    page.until(f"{sent} !== null && {sent}.naturalWidth === 8")  # the image, from the hub
    assert page.eval(f"{sent}.getAttribute('src')").startswith("/usher/images/")
    page.until(f"{form}.querySelectorAll('.pasted img').length === 0")
    assert page.eval(f"{form}.querySelector('input[name=images]').files.length") == 0
    assert page.eval(f"{form}.querySelector('textarea').value") == ""


def test_the_usher_box_grows_with_a_long_message(served: Served, chrome: Chrome) -> None:
    """The box to talk to the usher agent grows as a message gets longer, to
    a little under half its column, then scrolls; emptied, it is its size
    again."""
    page = chrome.open(f"{served.url}/overview")
    box = "document.querySelector('.usher-say textarea')"
    column = "document.querySelector('.usher').clientHeight"
    start = page.eval(f"{box}.offsetHeight")
    page.eval(f"{box}.value = 'one\\ntwo\\nthree\\nfour\\nfive\\nsix'")
    page.eval(f"{box}.dispatchEvent(new Event('input'))")
    six = page.eval(f"{box}.offsetHeight")
    assert six > start
    assert page.eval(f"{box}.scrollHeight <= {box}.clientHeight")  # all of it shows
    page.eval(f"{box}.value = 'line\\n'.repeat(200)")
    page.eval(f"{box}.dispatchEvent(new Event('input'))")
    tall = page.eval(f"{box}.offsetHeight")
    assert six < tall <= 0.45 * page.eval(column) + 1
    assert page.eval(f"{box}.scrollHeight > {box}.clientHeight")  # the rest scrolls
    page.eval(f"{box}.form.reset()")
    page.until(f"{box}.offsetHeight === {start}")


def test_discard_asks_in_a_dialog_first(hub: Hub, served: Served, chrome: Chrome) -> None:
    """A task card's "Discard" sits at the right of its row of buttons, and
    throws nothing away until the dialog it opens is answered yes."""
    make_repo(hub.project("alpha").path)
    name = served.wait(hub.start_task("alpha", "try an idea"))
    served.wait(hub.drain())
    path = served.call(lambda: hub.project(name).path)
    page = chrome.open(f"{served.url}/")
    button = "document.querySelector('#focus .card button.discard')"
    page.until(f"{button} !== null")
    row = f"{button}.parentElement.getBoundingClientRect().right"
    assert abs(page.eval(f"{button}.getBoundingClientRect().right - {row}")) < 1

    page.eval("window.asked = []; window.confirm = (q) => { window.asked.push(q); return false; }")
    page.eval(f"{button}.click()")
    page.settle()
    [asked] = page.eval("window.asked")
    assert asked.startswith(f"Discard {name}? Its session ends")
    assert path.exists()

    page.eval(f"window.confirm = () => true; {button}.click()")
    page.until("document.querySelector('#focus .notice')?.textContent.includes('Discarded')")
    assert not path.exists()


def test_cmd_delete_merges_and_closes_a_task_once_you_say_yes(
    hub: Hub, served: Served, chrome: Chrome
) -> None:
    """On a task's card ⌘⌫, Close's key on a repo's card, is Merge and
    close's, and asks first. Not while the reply box holds words."""
    make_repo(hub.project("alpha").path)
    name = served.wait(hub.start_task("alpha", "try an idea"))
    served.wait(hub.drain())
    path = served.call(lambda: hub.project(name).path)
    page = chrome.open(f"{served.url}/", platform="MacIntel")
    box = "document.querySelector('#focus .card textarea')"
    page.until(f"document.activeElement === {box}")
    page.eval("window.asked = []; window.confirm = (q) => { window.asked.push(q); return false; }")

    page.eval(f"{box}.value = 'half a reply'")
    page.press("Backspace", 8, CMD)
    assert page.eval("window.taken") is False and page.eval("window.asked") == []
    page.eval(f"{box}.value = ''")
    page.press("Backspace", 8, CMD)
    assert page.eval("window.taken") is True
    [asked] = page.eval("window.asked")
    assert asked.startswith(f"Merge and close {name}? Its session merges try-idea into")
    page.settle()
    assert path.exists() and page.eval(f"{box} !== null")

    # Said yes: a branch with nothing new is merged already, so it goes at once.
    page.eval("window.confirm = () => true")
    page.press("Backspace", 8, CMD)
    page.until("document.querySelector('#focus .notice')?.textContent.includes('merged already')")
    assert not path.exists()


def test_alt_and_a_number_sends_a_reply_the_card_offers(
    hub: Hub, served: Served, chrome: Chrome
) -> None:
    """⌥1, ⌥2 and ⌥3 send the replies a card offers, read by the key's place
    since on a Mac ⌥2 types "™". Not while the reply box holds words."""
    offered = ["Yes, merge it", "Not yet"]
    card_id = served.call(
        lambda: hub.store.add_card("beta", Kind.REPLY, "Merge it?", hub.clock(), offered)
    )
    page = chrome.open(f"{served.url}/", platform="MacIntel")
    box = "document.querySelector('#focus .card textarea')"
    page.until(f"document.activeElement === {box}")
    assert page.eval("document.querySelector('#focus .suggestion kbd').textContent") == "⌥1"

    page.eval(f"{box}.value = 'my own words'")
    page.press("™", 50, ALT, code="Digit2")
    assert page.eval("window.taken") is False
    page.settle()
    assert served.call(lambda: card_row(hub.store, card_id)).state is CardState.OPEN

    page.eval(f"{box}.value = ''")
    page.press("™", 50, ALT, code="Digit2")
    assert page.eval("window.taken") is True
    page.until("document.querySelector('#focus .suggestion') === null")
    served.wait(hub.drain())
    assert served.call(lambda: hub.project("beta").last_instruction) == "Not yet"


def test_a_reply_not_sent_is_kept_until_it_is(hub: Hub, served: Served, chrome: Chrome) -> None:
    """Words written in a card's reply box and left there, by skipping the
    card or leaving the page, are in its box again when the card comes back;
    once sent, they are gone."""
    served.call(lambda: hub.send("alpha", "a"))
    served.call(lambda: hub.send("beta", "b"))
    served.wait(hub.drain())
    page = chrome.open(f"{served.url}/")
    box = "document.querySelector('#focus form.answer textarea')"
    on = "document.querySelector('#focus form.answer').dataset.draft"
    page.until(f"{box} !== null && {on} === 'reply-beta'")  # beta weighs more
    typed = "new Event('input', {bubbles: true})"
    page.eval(f"{box}.value = 'half a thought'; {box}.dispatchEvent({typed})")
    page.eval("document.querySelector('#focus button.skip').click()")
    page.until(f"{on} === 'reply-alpha'")
    assert page.eval(f"{box}.value") == ""
    page.eval("location.reload()")
    page.until(f"{box} !== null && {on} === 'reply-alpha'")
    page.eval("document.querySelector('#focus button.skip').click()")
    page.until(f"{on} === 'reply-beta'")
    page.until(f"{box}.value === 'half a thought'")  # put back once the card is drawn

    page.eval("document.querySelector('#focus form.answer button[type=submit]').click()")
    page.until(f"{on} === 'reply-alpha'")
    # Let go once the swap has settled (htmx's afterSettle), a moment after it shows.
    page.until("localStorage.getItem('usher-draft:reply-beta') === null")
    served.wait(hub.drain())
    assert served.call(lambda: hub.project("beta").last_instruction) == "half a thought"


def test_cmd_up_goes_to_the_overview(hub: Hub, served: Served, chrome: Chrome) -> None:
    """⌘↑ goes to the overview from any other page, and the bar's link to it
    shows the key. Not in a box with something in it, where it goes to the
    start of the text, and not on the overview itself. Off a Mac, Ctrl+↑
    does it instead."""
    served.call(lambda: hub.store.add_card("beta", Kind.REPLY, "Done.", hub.clock()))
    page = chrome.open(f"{served.url}/", platform="MacIntel")
    reply = "document.querySelector('#focus .card textarea')"
    page.until(f"document.activeElement === {reply}")
    key = "getComputedStyle(document.querySelector('#bar .to-overview kbd')).display"
    assert page.eval(key) != "none"

    # In the reply box with words in it, or an image pasted with it, and in
    # the box to the usher agent with words in it, the key is the box's.
    page.eval(f"{reply}.value = 'half a reply'")
    page.press_up(CMD)
    assert page.eval("window.taken") is False
    page.eval(f"{reply}.value = ''")
    pasted = (
        "const t = new DataTransfer(); t.items.add(new File(['x'], 'a.png', {type: 'image/png'}));"
        "document.querySelector('#focus .card input[name=images]').files = t.files"
    )
    page.eval(pasted)
    page.press_up(CMD)
    assert page.eval("window.taken") is False
    page.eval("document.querySelector('#focus .card input[name=images]').value = ''")
    asking = "document.getElementById('usher-ask-text')"
    page.eval(f"{asking}.value = 'what next?'; {asking}.focus()")
    page.press_up(CMD)
    assert page.eval("window.taken") is False
    assert page.eval("location.pathname") == "/"

    # Ctrl+↑ is not the Mac's key. In the empty reply box, where the card
    # page puts the cursor, ⌘↑ goes to the overview.
    page.eval(f"{asking}.value = ''; {reply}.focus()")
    page.press_up(CTRL)
    assert page.eval("window.taken") is False
    page.press_up(CMD)
    page.until("location.pathname === '/overview' && document.readyState === 'complete'")

    # There it does nothing, and the bar shows no key.
    assert page.eval(key) == "none"
    page.press_up(CMD)
    assert page.eval("window.taken") is False

    # Off a Mac, from a session's page: Ctrl+↑, and not ⌘↑.
    page = chrome.open(f"{served.url}/projects/beta", platform="Linux x86_64")
    page.press_up(CMD)
    assert page.eval("window.taken") is False
    page.press_up(CTRL)
    page.until("location.pathname === '/overview'")


def test_esc_stops_the_session_on_its_page(
    hub: Hub, agent: ScriptedAgent, served: Served, chrome: Chrome
) -> None:
    """Esc on a session's page stops it while it works, as its Stop does,
    and its card comes in place. Not in a box with words in it, such as the
    usher agent's in the bar; an empty box does not keep it. With its card
    on screen, nothing works to stop."""
    agent.then(waits(asyncio.Event()))
    served.call(lambda: hub.send("alpha", "rewrite everything"))
    page = chrome.open(f"{served.url}/projects/alpha")
    page.until("document.querySelector('#session-state button.stop') !== null")
    asking = "document.getElementById('usher-ask-text')"
    page.eval(f"{asking}.value = 'what next?'; {asking}.focus()")
    page.press("Escape", 27)
    assert page.eval("window.taken") is False
    assert agent.stops == []

    page.eval(f"{asking}.value = ''")
    page.press("Escape", 27)
    assert page.eval("window.taken") is True
    page.until("document.querySelector('#focus .card') !== null")
    card = page.eval("document.querySelector('#focus .card .body').textContent")
    assert card.startswith("You stopped this session.")
    page.eval("document.activeElement.blur()")
    page.press("Escape", 27)
    assert page.eval("window.taken") is False
    assert len(agent.stops) == 1


def test_a_sessions_page_follows_its_work_then_shows_its_card(
    hub: Hub,
    agent: ScriptedAgent,
    served: Served,
    chrome: Chrome,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A session's page grows as the session works, with no reload: a tool
    call you opened stays open, and a page at its end stays at its end, as a
    terminal does, while one scrolled up stays put. When the turn ends, its
    card comes in place, on the same page, with the cursor in its box."""
    said: list[views.Entry] = [views.Said("user", "go")]
    monkeypatch.setattr(views, "transcript", reading(said))
    release = asyncio.Event()
    agent.then(waits(release))
    served.call(lambda: hub.send("alpha", "go"))
    page = chrome.open(f"{served.url}/projects/alpha")
    page.until("document.querySelector('#session-state')?.textContent.includes('Working')")

    said.append(views.ToolCall("Bash", "make test", "make test", None))
    call = "document.querySelector('#live-turns details.tool')"
    page.until(f"{call} !== null")
    page.eval(f"{call}.open = true")
    long = "\n\n".join(f"Step {n} of the work." for n in range(80))  # taller than the window
    said.append(views.Said("assistant", long))
    page.until("document.getElementById('live-turns').textContent.includes('Step 79')")
    assert page.eval(f"{call}.open") is True
    page.settle()
    at_end = "document.documentElement.scrollHeight - innerHeight - scrollY < 80"
    assert page.eval(at_end) is True

    # Its result: the call drawn again, still open.
    said[1] = views.ToolCall("Bash", "make test", "make test", "ok")
    page.until(f"{call}.querySelector('pre.result') !== null")
    assert page.eval(f"{call}.open") is True

    page.eval("window.scrollTo(0, 0)")
    said.append(views.Said("assistant", "One more step."))
    page.until("document.getElementById('live-turns').textContent.includes('One more step.')")
    page.settle()
    assert page.eval("scrollY") == 0

    said.append(views.Said("assistant", "done: go"))
    served.call(release.set)
    page.until("document.activeElement === document.querySelector('#focus .card textarea')")
    assert page.eval("location.pathname") == "/projects/alpha"
    assert page.eval("document.querySelector('#session-state')") is None


def test_earlier_turns_load_a_batch_above_and_keep_your_place(
    hub: Hub, served: Served, chrome: Chrome, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each click on "earlier turns" loads the turns just before, and what
    you were reading stays where it was, even from the very top of the page."""
    said: list[views.Entry] = []
    for n in range(20):
        said += [views.Said("user", f"ask {n}"), views.Said("assistant", "Some words.\n\n" * 30)]
    monkeypatch.setattr(views, "transcript", reading(said))
    served.call(lambda: hub.store.set_session_id("alpha", "s-1"))
    page = chrome.open(f"{served.url}/projects/alpha")
    page.settle()
    for top, before in ((17, 7), (7, 0)):
        page.eval("window.scrollTo(0, 0)")
        page.settle()
        # Its words: its own box grows a line over it once a turn is above.
        turn = f"document.querySelector('#turn-{top} .said')"
        at = page.eval(f"{turn}.getBoundingClientRect().top")
        page.eval("document.querySelector('.conversation .earlier button').click()")
        page.until(f"document.getElementById('turn-{before}') !== null")
        page.settle()
        assert abs(page.eval(f"{turn}.getBoundingClientRect().top") - at) < 2
        shown = "[...document.querySelectorAll('.conversation .turn')].map((t) => t.id)"
        assert page.eval(shown) == [f"turn-{n}" for n in range(before, 20)]
    assert page.eval("document.querySelector('.conversation .earlier')") is None


def test_a_focus_folds_the_other_projects_away(hub: Hub, served: Served, chrome: Chrome) -> None:
    """Started from a row, a focus block opens the row's session. On the
    overview the other projects are one closed line, however the rows are
    grouped; opening it is counted, and the next look at the page finds it
    closed again."""
    served.call(lambda: hub.send("alpha", "a"))
    served.call(lambda: hub.send("beta", "b"))
    served.wait(hub.drain())
    page = chrome.open(f"{served.url}/overview")
    page.eval("document.querySelector('#status-alpha .row-focus').click()")
    page.until("location.pathname === '/projects/alpha'")
    page.until("document.querySelector('#block')?.textContent.includes('staying on alpha until')")

    group = "document.querySelector('.group[data-key=held]')"
    for grouping in ("need", "none", "weight"):
        page = chrome.open(f"{served.url}/overview")
        page.eval(f"document.querySelector('#view-group button[data-group={grouping}]').click()")
        page.until(f"{group} !== null && {group}.classList.contains('folded')")
        assert "Other projects: held until" in page.eval(f"{group}.textContent")
        held = f"[...{group}.querySelectorAll('.row')].map((r) => r.dataset.name)"
        assert page.eval(held) == ["beta"]
        assert "waiting" not in page.eval(f"{group}.querySelector('.group-head').textContent")
    page.eval(f"{group}.querySelector('.group-head').click()")
    page.until(f"!{group}.classList.contains('folded')")
    until_true(served, lambda: len(hub.store.events_of("focus_peeked")) == 1)
    page.eval("document.querySelector('#view-group button[data-group=need]').click()")
    served.call(hub.clear_focus)
    page.until(f"{group} === null")  # the poll brings them back
    page.until("document.querySelector('.where-line .came') === null")  # both came before it


def until_true(served: Served, check: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 5
    while not served.call(check):
        assert time.monotonic() < deadline
        time.sleep(0.05)


def test_a_card_waits_while_you_write_what_comes_next(
    hub: Hub, agent: ScriptedAgent, served: Served, chrome: Chrome
) -> None:
    """A card that comes while you write under a session at work does not
    take the box away: a line says it is here, and shows it when asked, with
    the words in its reply box. The changes open beside it stay open."""
    make_repo(hub.project("alpha").path)
    (hub.project("alpha").path / "notes.md").write_text("# Notes\n")
    release = served.call(asyncio.Event)
    agent.then(waits(release))
    served.call(lambda: hub.send("alpha", "a"))
    page = chrome.open(f"{served.url}/projects/alpha")
    box = "document.querySelector('.next form.instruct textarea')"
    page.until(f"{box} !== null")
    page.eval("document.querySelector('#focus .show-changes').click()")
    page.until("!!document.querySelector('#focus .artifact.changes .change-files')")
    page.eval(
        f"{box}.value = 'then the tests';"
        f"{box}.dispatchEvent(new Event('input', {{bubbles: true}}));"
        "document.querySelector('#focus .artifact.changes').dataset.mine = 'yes'"
    )
    served.call(release.set)
    served.wait(hub.drain())
    page.until("document.querySelector('.card-came')?.hidden === false")
    assert page.eval(f"{box}.value") == "then the tests"
    assert page.eval("document.querySelector('#focus .card')") is None

    page.eval("document.querySelector('.card-came button').click()")
    reply = "document.querySelector('#focus .card form.answer textarea')"
    page.until(f"{reply}?.value === 'then the tests'")
    assert page.eval("localStorage.getItem('usher-draft:instruct-alpha')") is None
    assert page.eval("localStorage.getItem('usher-draft:reply-alpha')") == "then the tests"
    changes = "document.querySelector('#focus .artifact.changes')"
    assert page.eval(f"[{changes}.dataset.mine, {changes}.hidden]") == ["yes", False]
    page.eval("localStorage.removeItem('usher-draft:reply-alpha')")  # the other tests' pages


LINES = "[...document.querySelectorAll('.change-view pre.diff > span[data-n]')]"
STRIP = "document.querySelector('#focus .comments')"


def drag(first: int, last: int) -> str:
    """Press on one line's number, and let go on another's."""
    return (
        f"(() => {{ const [a, b] = [{LINES}[{first}], {LINES}[{last}]];"
        "a.scrollIntoView({block: 'center'});"
        "const at = (line) => { const r = line.getBoundingClientRect();"
        "return {bubbles: true, cancelable: true, button: 0, clientX: r.left + 4,"
        "clientY: r.top + r.height / 2}; };"
        "a.dispatchEvent(new PointerEvent('pointerdown', at(a)));"
        "b.dispatchEvent(new PointerEvent('pointermove', at(b)));"
        "b.dispatchEvent(new PointerEvent('pointerup', at(b))); })()"
    )


def write_comment(text: str) -> str:
    return (
        "(() => { const box = document.querySelector('pre.diff .comment-edit textarea');"
        f"box.value = {json.dumps(text)};"
        "box.dispatchEvent(new KeyboardEvent('keydown',"
        "{key: 'Enter', metaKey: true, bubbles: true, cancelable: true})); })()"
    )


def test_comments_on_lines_of_the_changes_go_with_the_reply(
    hub: Hub, agent: ScriptedAgent, served: Served, chrome: Chrome
) -> None:
    alpha = make_repo(hub.project("alpha").path)
    (alpha / "README.md").write_text("one\ntwo\n```\n")
    served.call(lambda: hub.store.add_card("alpha", Kind.REPLY, "Done.", hub.clock()))
    page = chrome.open(f"{served.url}/")
    try:
        page.eval("document.querySelector('#focus .show-changes').click()")
        page.until("!!document.querySelector('.change-view pre.diff')")
        # -hello, +one, +two, +```: a click on a removed line's number, then a
        # drag over two added ones.
        assert page.eval(f"{LINES}.map((l) => l.dataset.n)") == ["1", "1", "2", "3"]
        page.eval(drag(0, 0))
        page.eval(write_comment("Why drop this?"))
        page.eval(drag(3, 2))  # upwards is as good
        assert page.eval("document.querySelectorAll('pre.diff .picked').length") == 2
        page.eval(write_comment("Close the fence."))
        assert page.eval("document.querySelectorAll('pre.diff .picked').length") == 0
        assert page.eval("document.querySelectorAll('pre.diff .comment-note').length") == 2
        assert page.eval(f"{STRIP}.hidden") is False
        assert page.eval(
            f"[...{STRIP}.querySelectorAll('.comment-where')].map((w) => w.textContent)"
        ) == [
            "README.md, removed line 1",
            "README.md, lines 2-3",
        ]

        # A key does not close the card past them; they outlast a reload.
        page.eval(
            "document.dispatchEvent(new KeyboardEvent('keydown',"
            "{key: 'Backspace', metaKey: true, bubbles: true}))"
        )
        page = chrome.open(f"{served.url}/")
        page.until(f"{STRIP}?.querySelectorAll('.comment-note').length === 2")

        # One is changed in the list, and a third dropped.
        page.eval("document.querySelector('#focus .show-changes').click()")
        page.until("document.querySelectorAll('pre.diff .comment-note').length === 2")
        page.eval(drag(1, 1))
        page.eval(write_comment("Never mind."))
        page.eval(
            f"[...{STRIP}.querySelectorAll('.comment-note')][2].querySelector('.link:last-child').click()"
        )
        assert page.eval(f"{STRIP}.querySelectorAll('.comment-note').length") == 2
        page.eval(f"{STRIP}.querySelector('.comment-note .link').click()")
        page.eval(
            f"{STRIP}.querySelector('textarea').value = 'Keep this line.';"
            f"{STRIP}.querySelector('.comment-edit .primary').click()"
        )

        page.eval(
            "document.querySelector('#focus form.answer textarea').value = 'Two things.';"
            "document.querySelector('#focus form.answer button.primary').click()"
        )
        until_true(served, lambda: len(agent.sent) == 1)
        assert agent.sent[0].prompt.replace("\r\n", "\n") == (
            "Two things.\n\n"
            "On `README.md`, removed line 1:\n\n```diff\n-hello\n```\n\nKeep this line.\n\n"
            "On `README.md`, lines 2-3:\n\n````diff\n+two\n+```\n````\n\nClose the fence."
        )
        page.until("localStorage.getItem('usher-comments:alpha') === null")
    finally:
        page.eval("localStorage.removeItem('usher-comments:alpha')")  # the other tests' pages


def test_comments_stay_when_a_reply_does_not_go_and_go_with_an_offered_one(
    hub: Hub, agent: ScriptedAgent, served: Served, chrome: Chrome
) -> None:
    make_repo(hub.project("alpha").path)
    card = served.call(
        lambda: hub.store.add_card("alpha", Kind.REPLY, "Ok?", hub.clock(), replies=["Yes"])
    )
    kept = [
        {
            "id": "1",
            "file": "README.md",
            "at": "",
            "lines": [{"n": 1, "old": False, "text": " hello"}],
            "text": "Say more.",
        }
    ]
    page = chrome.open(f"{served.url}/")
    try:
        page.eval(f"keepComments('alpha', {json.dumps(kept)})")
        real = hub.act

        def refuses(*args: Any, **kwargs: Any) -> None:
            raise HubError("Not now.")

        hub.act = refuses
        page.eval(
            "document.querySelector('#focus form.answer textarea').value = 'Hm.';"
            "document.querySelector('#focus form.answer button.primary').click()"
        )
        page.until("document.querySelector('#focus .card .error')?.textContent === 'Not now.'")
        page.until("document.querySelector('#focus form.answer textarea').value === 'Hm.'")
        assert page.eval(f"{STRIP}.querySelectorAll('.comment-note').length") == 1
        hub.act = real

        page.eval("document.querySelector('#focus form.answer textarea').value = ''")
        page.eval("document.querySelector('#focus .suggestion').click()")
        until_true(served, lambda: len(agent.sent) == 1)
        assert (
            agent.sent[0].prompt.replace("\r\n", "\n").startswith("Yes\n\nOn `README.md`, line 1:")
        )
        assert served.call(lambda: hub.store.card(card)) is not None
        page.until("localStorage.getItem('usher-comments:alpha') === null")
    finally:
        page.eval(
            "localStorage.removeItem('usher-comments:alpha');"
            "localStorage.removeItem('usher-draft:reply-alpha')"
        )


COLUMN = "document.querySelector('#focus .artifacts')"
COLUMN_WIDTH = f"{COLUMN}.getBoundingClientRect().width"
BAR_MIDDLE = (
    "(() => { const r = document.querySelector('#focus .divider').getBoundingClientRect();"
    " return [r.left + r.width / 2, r.top + r.height / 2]; })()"
)


def test_the_bar_beside_a_card_drags_and_is_kept(hub: Hub, served: Served, chrome: Chrome) -> None:
    """The bar between a card and its column gives the column more room when
    dragged, and the next card opens with the column as it was left. A
    double-click goes back to half and half. (Lost from 2026-12-02, when the
    overview's split shared the bar's script, to 2026-12-05.)"""
    (hub.project("beta").path / "notes.md").write_text("# Notes\n")
    body = "See [the notes](notes.md)."
    served.call(lambda: hub.store.add_card("beta", Kind.REPLY, body, hub.clock()))
    page = chrome.open(f"{served.url}/")
    try:
        page.until(f"{COLUMN} !== null && !{COLUMN}.hidden")
        half = page.eval(COLUMN_WIDTH)
        x, y = page.eval(BAR_MIDDLE)
        page.drag((x, y), (x - 200, y))
        wider = page.eval(COLUMN_WIDTH)
        assert wider - half == pytest.approx(200, abs=12)

        page = chrome.open(f"{served.url}/projects/beta")  # its next draw keeps it
        page.until(f"{COLUMN} !== null && !{COLUMN}.hidden")
        assert page.eval(COLUMN_WIDTH) == pytest.approx(wider, abs=2)

        page.eval(
            "document.querySelector('#focus .divider')"
            ".dispatchEvent(new MouseEvent('dblclick', { bubbles: true }))"
        )
        assert page.eval(COLUMN_WIDTH) == pytest.approx(half, abs=2)
    finally:
        page.eval("localStorage.removeItem('usher.columnShare')")  # the other tests' pages


def rect(selector: str) -> str:
    return f"document.querySelector({json.dumps(selector)}).getBoundingClientRect()"


LIST, DIFFS, SIDE = rect(".change-files"), rect(".change-diffs"), rect(".change-side")
ABOUT, VIEW = rect(".change-about"), rect(".change-view")
BESIDE = f"{LIST}.right <= {DIFFS}.left && {ABOUT}.right <= {DIFFS}.left"
ABOUT_OPEN = "document.querySelector('.change-about').open"
ON_TOP = f"{LIST}.left === {DIFFS}.left && {LIST}.right === {DIFFS}.right"
MARKED = (
    "[...document.querySelectorAll('.change-files a')]"
    ".flatMap((a, i) => a.classList.contains('current') ? [i] : [])"
)
BAR_BOTTOM = "document.getElementById('bar').getBoundingClientRect().bottom"


def file_top(n: int) -> str:
    return rect(f"#change-{n}") + ".top"


# Each folder in the list, as it reads, and whether any is cut short.
FOLDERS = "[...document.querySelectorAll('.change-files .folder')].map((f) => f.textContent)"
FOLDER_CUT = (
    "[...document.querySelectorAll('.change-files .folder, .change-files .path')]"
    ".some((f) => f.scrollWidth > f.clientWidth)"
)
# Deep enough to take two lines in the narrowest list beside a card.
DEEP = "src/payments/api/v2/handlers/refunds_and_disputes/"
HANDLERS = f"services/payments/{DEEP}"


def marked(n: int) -> str:
    return f"JSON.stringify({MARKED}) === '[{n}]'"


def test_the_changes_page_has_the_list_beside_the_diffs_and_marks_the_one_in_view(
    hub: Hub, served: Served, chrome: Chrome
) -> None:
    """A card's "changes" opens the changes on a page of their own, and its
    "beside" in the column beside the card, hidden until then. On the page
    the list of changed files stands in a wide column at the left of the
    diffs, which start at the top, under a line of totals that opens on the
    commits, merge and push; the file whose diff is in view is marked
    in the list as they scroll, and so is one clicked in it, though the last
    cannot scroll up to the top. A narrow window keeps the list over the
    diffs. The Changes tab beside a card keeps its list over the diffs too,
    marking as it goes. Either way the list is a file tree: each folder once,
    in full, wrapped where it must be, its files under it by name."""
    alpha = make_repo(hub.project("alpha").path)
    folders = [HANDLERS] * 4 + ["services/payments/tests/"] * 3
    for n, folder in enumerate(folders, 1):
        (alpha / folder).mkdir(parents=True, exist_ok=True)
        (alpha / folder / f"f{n}.py").write_text("".join(f"line_{i} = {i}\n" for i in range(40)))
    (alpha / "f8.py").write_text("short = 1\n")
    served.call(lambda: hub.store.add_card("alpha", Kind.REPLY, "Done.", hub.clock()))
    page = chrome.open(f"{served.url}/")
    footer = "#focus .card footer.raw"
    page.until(f"!!document.querySelector('{footer} .show-changes')")
    assert page.eval(f"{COLUMN}.hidden")
    # A plain click on the card's "changes" is left to the browser, to open
    # the page; one on "beside" is the page's (seen by a listener after it,
    # which stops the browser either way).
    taken = (
        "window.addEventListener('click', (e) => "
        "{ window.taken = e.defaultPrevented; e.preventDefault(); }, { once: true })"
    )
    page.eval(taken)
    page.eval(f"document.querySelector('{footer} a[target=_blank]:not(.show-changes)').click()")
    assert page.eval("window.taken") is False
    assert page.eval(f"{COLUMN}.hidden")

    # The Changes tab beside the card: the list over the diffs, marking.
    page.eval(taken)
    page.eval(f"document.querySelector('{footer} .show-changes').click()")
    assert page.eval("window.taken") is True
    assert not page.eval(f"{COLUMN}.hidden")
    page.until("!!document.querySelector('#focus .change-view')")
    page.settle()
    assert page.eval(ON_TOP)
    assert page.eval(MARKED) == [0]
    assert page.eval(FOLDERS) == [
        "services/payments/",
        DEEP,
        "tests/",
    ]
    assert page.eval(FOLDER_CUT) is False
    # The column dragged as narrow as it goes: a long folder wraps, not cut.
    split = "document.querySelector('#focus[data-split]').style"
    page.eval(f"{split}.setProperty('--column-share', '320px')")  # as a drag leaves it
    page.settle()
    deep = "document.querySelectorAll('.change-files .folder')[1]"
    one_line = "document.querySelector('.change-files a').clientHeight"
    assert page.eval(f"{deep}.clientHeight > 1.5 * {one_line}")
    assert page.eval(FOLDER_CUT) is False
    page.eval(f"{split}.removeProperty('--column-share')")
    page.settle()
    page.eval("document.querySelectorAll('.change-file').forEach((d) => { d.open = true; })")
    for _ in range(2):  # the second once the list is pinned
        page.eval(f"{COLUMN}.scrollTop += {file_top(6)} - {LIST}.bottom")
        page.settle()
    page.until(marked(5))

    # The page of its own: all but the diffs at their left, pinned under the bar.
    page = chrome.open(f"{served.url}/projects/alpha/diff")
    page.settle()
    assert page.eval(BESIDE)
    assert page.eval(FOLDER_CUT) is False
    assert page.eval(f"{DIFFS}.top - {SIDE}.top") == pytest.approx(0, abs=1)
    assert page.eval(f"{SIDE}.width / {VIEW}.width") > 1 / 3
    # All but the list folded to the line of totals, which opens on the rest.
    assert page.eval(ABOUT_OPEN) is False
    assert page.eval(f"{LIST}.top - {SIDE}.top") < 40
    page.eval("document.querySelector('.change-about summary').click()")
    assert page.eval(ABOUT_OPEN) is True
    git_gui = "document.querySelector('.change-about .diff-summary .link')"
    assert page.eval(f"{git_gui}.textContent") == "git gui"
    assert page.eval(f"{git_gui}.getBoundingClientRect().height") > 0
    assert page.eval(BESIDE)
    page.eval("document.querySelector('.change-about summary').click()")
    page.settle()
    assert page.eval(MARKED) == [0]
    # A file clicked in the list goes to the top, marked.
    page.eval("document.querySelectorAll('.change-files a')[2].click()")
    page.until(marked(2))
    assert page.eval(f"{file_top(3)} - {BAR_BOTTOM}") == pytest.approx(6, abs=2)
    assert 0 <= page.eval(f"{SIDE}.top - {BAR_BOTTOM}") < 20
    # The last, too short to reach the top, is marked all the same.
    page.eval("document.querySelectorAll('.change-files a')[7].click()")
    page.until(marked(7))
    assert page.eval(f"{file_top(8)} - {BAR_BOTTOM}") > 50
    # Scrolled by hand, the mark follows the diff at the top.
    page.eval(f"window.scrollBy(0, {file_top(5)} - {BAR_BOTTOM})")
    page.until(marked(4))

    # A narrow window keeps the list over the diffs.
    metrics = {"width": 900, "height": 900, "deviceScaleFactor": 1, "mobile": False}
    chrome.send("Emulation.setDeviceMetricsOverride", metrics, page.session)
    page.settle()
    assert page.eval(ON_TOP)
    chrome.send("Emulation.clearDeviceMetricsOverride", {}, page.session)


def test_always_allow_in_this_repo_shows_the_rule_before_it_is_kept(
    hub: Hub, agent: ScriptedAgent, served: Served, chrome: Chrome
) -> None:
    """⌘⇧↩ opens the rule the button would keep, with the cursor in it; Esc
    closes it, leaving the polls and the reload for an update free to swap
    the card; ↩ in it saves the rule as edited and allows the request."""
    agent.then(asks("pytest -q tests", rules=("Bash(pytest:*)",)))
    served.call(lambda: hub.send("alpha", "test it"))
    served.wait(until(lambda: hub.queue()))
    page = chrome.open(f"{served.url}/", platform="MacIntel")
    form = "document.querySelector('#focus .card form.allow-repo')"
    box = f"{form}.querySelector('textarea')"
    page.until(f"{form} !== null")
    assert page.eval(f"{form}.hidden") is True
    assert page.eval("pageBusy()") is False  # its rule is not words being written

    page.press("Enter", 13, CMD | SHIFT)
    page.until(f"!{form}.hidden && document.activeElement === {box}")
    assert page.eval(f"{box}.value") == "Bash(pytest:*)"
    page.press("Escape", 27)
    page.until(f"{form}.hidden")
    page.eval("document.querySelector('#focus .allow-repo-open').click()")
    page.until(f"!{form}.hidden && document.activeElement === {box}")

    page.eval(f"{box}.value = 'Bash(pytest -q:*)'")
    page.press("Enter", 13)
    page.until("document.querySelector('#focus .notice')?.textContent.includes('Allowed.')")
    served.wait(hub.drain())
    assert served.call(lambda: [r.rule for r in hub.store.rules("alpha")]) == ["Bash(pytest -q:*)"]
