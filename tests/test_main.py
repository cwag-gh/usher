from __future__ import annotations

import signal

import pytest
import uvicorn

from usher.__main__ import HubServer, banner, listen
from usher.hub import Hub
from usher.web import create_app


def test_a_signal_tells_the_hub_it_is_stopping_at_once(hub: Hub) -> None:
    """Before the sessions' CLIs, which Ctrl-C reaches too, end their turns."""
    server = HubServer(uvicorn.Config(create_app(hub)), hub)
    server.handle_exit(signal.SIGINT, None)
    assert hub.stopping
    assert server.should_exit


def test_banner_shows_where_the_pages_are() -> None:
    text = banner(8765)
    assert "http://127.0.0.1:8765/" in text
    assert "http://127.0.0.1:8765/overview" in text


def test_a_second_hub_cannot_take_a_port_in_use() -> None:
    first = listen(0)  # any free port
    try:
        port = first.getsockname()[1]
        with pytest.raises(OSError):
            listen(port).close()
    finally:
        first.close()
