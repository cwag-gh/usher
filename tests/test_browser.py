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
from usher.cards import Action, Kind
from usher.hub import Hub
from usher.usher_agent import UsherAgent
from usher.web import create_app

from conftest import make_repo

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

    def open(self, url: str) -> Page:
        """A new tab, once `url` has loaded in it."""
        target = self.send("Target.createTarget", {"url": "about:blank"})["targetId"]
        attached = self.send("Target.attachToTarget", {"targetId": target, "flatten": True})
        page = Page(self, str(attached["sessionId"]))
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


@pytest.fixture(scope="module")
def chrome(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Chrome]:
    assert CHROME is not None
    browser = Chrome(CHROME, tmp_path_factory.mktemp("chrome"))
    yield browser
    browser.close()


class Served:
    """The app on a port of its own, its event loop in a thread. `call` runs
    a function on that loop, as everything touching the hub must."""

    def __init__(self, hub: Hub) -> None:
        app = create_app(hub)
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

    # It opens at the latest message, with no button.
    page.settle()
    assert page.eval(f"{LOG}.scrollHeight > {LOG}.clientHeight + 500")  # it has a way to scroll
    assert page.eval(AT_FOOT)
    assert page.eval(f"{JUMP}.hidden")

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
    # answer (here, that this hub has no usher agent).
    page.eval(f"{SCROLL_TOP} = 0")
    page.settle()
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
    """The repo's own card closed while its task's row stands for it: the 2-
    second poll stops sending its row, and the page takes it off, without a
    reload; grouped by repo, the heading keeps the repo's colour. A row being
    written in stays, and so does the page."""
    make_repo(hub.project("alpha").path)
    served.call(lambda: hub.send("alpha", "route the alarms"))
    served.wait(hub.drain())
    task = served.wait(hub.start_task("alpha", "fix the login bug"))
    served.wait(hub.drain())
    page = chrome.open(f"{served.url}/overview")
    page.eval("document.querySelector('#view-group button[data-group=repo]').click()")
    page.eval("window.notReloaded = true")
    assert page.eval(f"!!{row('alpha')} && !!{row(task)}")

    [card] = served.call(lambda: hub.store.open_cards("alpha"))
    served.call(lambda: hub.act(card.id, Action.CLOSE))
    page.until(f"!{row('alpha')}", timeout=6)
    assert page.eval(f"!!{row(task)} && window.notReloaded")
    swatch = "document.querySelector('.group-head .swatch').style.getPropertyValue('--hue')"
    assert page.eval(swatch) == str(views.PROJECT_HUES[0])

    # Words in the task's box: its card closed, its row stays, and the page is
    # not reloaded for the repo's compact row the poll now sends.
    page.eval(f"{row(task)}.querySelector('textarea').value = 'and the docs'")
    poller = "document.getElementById('poller').getAttribute('hx-get')"
    before = page.eval(poller)
    [card] = served.call(lambda: hub.store.open_cards(task))
    served.call(lambda: hub.act(card.id, Action.CLOSE))
    page.until(f"{poller} !== {json.dumps(before)}", timeout=6)
    page.settle()
    assert page.eval(f"!!{row(task)} && !{row('alpha')} && window.notReloaded")
