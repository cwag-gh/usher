from __future__ import annotations

import signal
from pathlib import Path

import pytest
import uvicorn

from usher import relay
from usher.__main__ import HubServer, banner, listen, main
from usher.hub import Hub
from usher.web import create_app, hub_key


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
    assert "key" not in text
    assert "for its buttons to work: http://127.0.0.1:8765/key/k1" in banner(8765, key="k1")


def test_the_key_is_printed_for_update_hub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """scripts/update-hub.sh reads the key so, for the config start-hub.sh
    gives the hub: the database's, kept beside its relays."""
    monkeypatch.setenv("HOME", str(tmp_path))  # where the relays' folders go
    config = tmp_path / "usher.toml"
    config.write_text(f'[[project]]\nname = "a"\npath = "{tmp_path}"\n')
    main(["--config", str(config), "--print-key"])
    key = capsys.readouterr().out.strip()
    assert len(key) >= 40
    assert hub_key(relay.home_for(tmp_path / "usher.db")) == key


def test_a_second_hub_cannot_take_a_port_in_use() -> None:
    first = listen(0)  # any free port
    try:
        port = first.getsockname()[1]
        with pytest.raises(OSError):
            listen(port).close()
    finally:
        first.close()
