"""`uv run usher`: start the hub on http://127.0.0.1:8765.

Start it from a plain terminal, never from inside a Claude Code session.
"""

from __future__ import annotations

import argparse
import logging
import socket
from pathlib import Path
from types import FrameType

import uvicorn

from usher import relay
from usher.agent import SdkAgent, scrub_hub_venv, scrub_session_env
from usher.config import ConfigError, load_config
from usher.db import Store
from usher.hub import Hub
from usher.usher_agent import SdkBrain
from usher.web import create_app

log = logging.getLogger("usher")
HOST = "127.0.0.1"


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="usher", description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("usher.toml"))
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--verbose", action="store_true", help="also log the CLI's stderr")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if args.verbose:
        for noisy in ("asyncio", "httpcore", "httpx", "markdown_it"):
            logging.getLogger(noisy).setLevel(logging.INFO)

    removed = scrub_session_env()
    if removed:
        log.warning(
            "started from inside a Claude Code session; removed %s so Usher sessions "
            "do not inherit them. Start the hub from a plain terminal.",
            ", ".join(removed),
        )
    if scrub_hub_venv():
        log.info("took Usher's own virtualenv off the environment sessions inherit")

    try:
        config = load_config(args.config)
    except ConfigError as e:
        parser.exit(2, f"usher: {e}\n")
    for p in config.projects:
        if not (p.path / ".git").exists():
            log.warning(
                "%s: %s is not a git repo root; 'always allow' rules go to the "
                "enclosing repo's root (docs/sdk-notes.md, note 7)",
                p.name,
                p.path,
            )

    # Take the port before touching the database: a second hub started by
    # mistake must not run recovery against the database of one already running.
    try:
        sock = listen(args.port)
    except OSError as e:
        parser.exit(
            2,
            f"usher: cannot listen on {HOST}:{args.port} ({e.strerror}). "
            "Is the hub already running? Choose another port with --port.\n",
        )

    store = Store.open(config.db_path)
    store.sync_projects(config.projects)
    # Sessions run in relays that outlive the hub, one folder of them per database.
    agent = SdkAgent(relay.home_for(config.db_path))
    hub = Hub(store, agent, [p.name for p in config.projects])
    hub.recover()
    count = len(config.projects)
    log.info("database %s; %d project%s", config.db_path, count, "" if count == 1 else "s")
    print(banner(args.port), flush=True)
    brain = SdkBrain(config.usher_model)  # the usher agent, on the overview
    server = HubServer(uvicorn.Config(create_app(hub, brain=brain), log_level="warning"), hub)
    server.run(sockets=[sock])


class HubServer(uvicorn.Server):
    """Tells the hub it is stopping the moment Ctrl-C (or a kill) arrives.

    Ctrl-C reaches the sessions' CLIs as well, since they share the terminal,
    and each ends its turn with an error a few milliseconds later. The hub must
    already know it is stopping when it reads those, or it takes them for real
    errors: the overview says "error" and the card shows a bare error code.
    """

    def __init__(self, config: uvicorn.Config, hub: Hub) -> None:
        super().__init__(config)
        self.hub = hub

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        self.hub.stopping = True
        super().handle_exit(sig, frame)


def listen(port: int) -> socket.socket:
    """A listening socket on the loopback address, set up as uvicorn sets up its own."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((HOST, port))
        sock.listen(128)
    except OSError:
        sock.close()
        raise
    sock.set_inheritable(True)
    return sock


def banner(port: int) -> str:
    base = f"http://{HOST}:{port}"
    return "\n".join(
        [
            f"Usher is running at {base}/",
            f"  next card: {base}/",
            f"  overview:  {base}/overview",
            "Press Ctrl-C to stop.",
        ]
    )


if __name__ == "__main__":
    main()
