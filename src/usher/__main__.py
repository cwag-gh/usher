"""`uv run usher`: start the hub on http://127.0.0.1:8765.

Start it from a plain terminal, never from inside a Claude Code session.
`scripts/start-hub.sh` runs it under the supervisor, which can update it.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import socket
from pathlib import Path
from types import FrameType

import uvicorn

from usher import git, hublog, memory, recall, relay
from usher.agent import SdkAgent, scrub_hub_venv, scrub_secrets, scrub_session_env
from usher.cli import Choice, Watch
from usher.config import ConfigError, load_config
from usher.db import DatabaseBusy, Store, lock
from usher.hub import Hub
from usher.push import PushOffer
from usher.supervisor import HOST, listen
from usher.update import Updates
from usher.usher_agent import SdkBrain
from usher.web import create_app, hub_key, key_cookie

log = logging.getLogger("usher")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="usher", description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("usher.toml"))
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--verbose", action="store_true", help="also log the CLI's stderr")
    # The listening socket, from the supervisor, in place of --port.
    parser.add_argument("--fd", type=int, help=argparse.SUPPRESS)
    parser.add_argument(
        "--print-key",
        action="store_true",
        help="print the key pages need to act on this config's hub, and stop",
    )
    args = parser.parse_args(argv)
    if args.print_key:  # for scripts/update-hub.sh
        try:
            config = load_config(args.config)
        except ConfigError as e:
            parser.exit(2, f"usher: {e}\n")
        print(hub_key(relay.home_for(config.db_path)))
        return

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
    # Before anything is started: what the supervisor said leaves the environment.
    updates = Updates.from_env()

    try:
        config = load_config(args.config)
    except ConfigError as e:
        parser.exit(2, f"usher: {e}\n")
    secrets = scrub_secrets(config.keep_env)
    if secrets:
        log.info(
            "took %s out of the environment sessions inherit; usher.toml's keep_env "
            "keeps a name in it",
            ", ".join(secrets),
        )
    # Take the port before touching the database: a second hub started by
    # mistake must not run recovery against the database of one already running.
    if args.fd is not None:
        sock = socket.socket(fileno=args.fd)
    else:
        try:
            sock = listen(args.port)
        except OSError as e:
            parser.exit(
                2,
                f"usher: cannot listen on {HOST}:{args.port} ({e.strerror}). "
                "Is the hub already running? Choose another port with --port.\n",
            )
    # And hold the database: one hub at a time takes up its sessions. Under
    # the supervisor the last hub has let go by now; this waits if not.
    try:
        held = lock(config.db_path)
    except DatabaseBusy as e:
        parser.exit(2, f"usher: {e}. Is another hub running on it?\n")

    # The log in a file too, for the usher agent; one per database, as the relays.
    log_file = relay.home_for(config.db_path) / hublog.FILE
    hublog.attach(log_file)
    store = Store.open(config.db_path)
    store.sync_projects(config.projects)
    # The newer of the installed `claude` and the SDK's bundled one, for
    # sessions, their one-off calls and the usher agent alike (cli.py).
    claude = Choice.now()
    level, line = claude.report()
    log.log(level, "%s", line)
    # Sessions run in relays that outlive the hub, one folder of them per database.
    agent = SdkAgent(relay.home_for(config.db_path), claude.chosen)
    # With usher.toml, which a repo added on the overview is written to.
    hub = Hub(
        store,
        agent,
        [p.name for p in config.projects],
        config=args.config.resolve(),
        idle_compaction=config.idle_compaction,
        may_send=[p.name for p in config.projects if p.usher_may_send],
    )
    hub.recover()
    count = len(config.projects)
    log.info("database %s; %d project%s", config.db_path, count, "" if count == 1 else "s")
    if updates.note:
        log.warning("%s", updates.note)
    # The key pages need to act on the hub; printed, not logged, so that
    # hub.log does not hold it.
    port = sock.getsockname()[1]
    key = hub_key(relay.home_for(config.db_path))
    print(banner(port, updates.commit, key), flush=True)
    # The usher agent, on the overview. It reads, and files in the backlog of,
    # the main checkout of the repo this hub's code was checked out from.
    usher_repo = asyncio.run(git.main_checkout(updates.checkout))
    brain = SdkBrain(config.usher_model, repo=usher_repo, cli_path=claude.path)
    # "push" in the bar: that checkout's branch an update moves to, Usher's
    # master. Only under the supervisor, as "update": a preview hub's pages
    # may be clicked by a session's script, and a push leaves this machine.
    pushes = None
    if usher_repo is not None and updates.offered:
        pushes = PushOffer("Usher", usher_repo, updates.branch)
    app = create_app(
        hub,
        brain=brain,
        updates=updates,
        usher_repo=usher_repo,
        hub_log=log_file,
        key=key,
        cookie=key_cookie(port),
        pushes=pushes,
        # Its memory beside the database, and the CLI's transcripts of its
        # model sessions, which it searches for past chats.
        usher_memory=memory.path_for(config.db_path),
        usher_transcripts=recall.folder_for(brain.cwd),
        weekly_read=True,
        # The bar warns when the installed `claude` outgrows the one chosen.
        claude=Watch(claude),
    )
    server = HubServer(uvicorn.Config(app, log_level="warning"), hub)
    try:
        server.run(sockets=[sock])
    finally:
        held.close()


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


def banner(port: int, commit: str | None = None, key: str | None = None) -> str:
    base = f"http://{HOST}:{port}"
    which = f" {commit[:7]}" if commit else ""
    lines = [
        f"Usher{which} is running at {base}/",
        f"  next card: {base}/",
        f"  overview:  {base}/overview",
    ]
    if key:
        lines.append(f"  key, once per browser, for its buttons to work: {base}/key/{key}")
    return "\n".join([*lines, "Press Ctrl-C to stop."])


if __name__ == "__main__":
    main()
