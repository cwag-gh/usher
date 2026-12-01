"""`uv run usher`: start the hub on http://127.0.0.1:8765.

Start it from a plain terminal, never from inside a Claude Code session.
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

import uvicorn

from usher.agent import SdkAgent, scrub_session_env
from usher.config import ConfigError, load_config
from usher.db import Store
from usher.hub import Hub
from usher.web import create_app

log = logging.getLogger("usher")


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

    store = Store.open(config.db_path)
    store.sync_projects(config.projects)
    hub = Hub(store, SdkAgent(), [p.name for p in config.projects])
    hub.recover()
    log.info("database %s; %d projects", config.db_path, len(config.projects))
    uvicorn.run(create_app(hub), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
