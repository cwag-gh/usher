"""The hub's log, kept in a file as well as printed, so that the usher agent
can read what went wrong (its `hub_log` tool). One file per database, in its
relays' folder (relay.home_for), so a preview hub keeps a log of its own.
"""

from __future__ import annotations

import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

FILE = "hub.log"
FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
MAX_BYTES = 1_000_000  # then it starts over, keeping the last two
TAIL_BYTES = 256_000  # of the file read for its latest records
TEXT_LIMIT = 12_000  # characters the agent is given
# A record's first line; the lines after it, up to the next, are its traceback.
RECORD = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} (\w+) ")
TROUBLE = {"WARNING", "ERROR", "CRITICAL"}


def attach(path: Path) -> None:
    """Keep the hub's log, from INFO up, in `path` too."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(path, maxBytes=MAX_BYTES, backupCount=2)
    handler.setLevel(logging.INFO)
    handler.setFormatter(logging.Formatter(FORMAT))
    logging.getLogger().addHandler(handler)


def records(text: str) -> list[tuple[str, str]]:
    """The log's records, each its level and its lines; lines before the
    first record, cut off by reading from the middle, are left out."""
    found: list[tuple[str, list[str]]] = []
    for line in text.splitlines():
        m = RECORD.match(line)
        if m:
            found.append((m.group(1), [line]))
        elif found:
            found[-1][1].append(line)
    return [(level, "\n".join(lines)) for level, lines in found]


def read(path: Path | None, count: int, everything: bool) -> str:
    """The latest `count` records: warnings and errors only, unless
    `everything`."""
    if path is None or not path.is_file():
        return "This hub keeps no log file."
    with path.open("rb") as f:
        f.seek(max(0, path.stat().st_size - TAIL_BYTES))
        text = f.read().decode(errors="replace")
    found = [r for level, r in records(text) if everything or level in TROUBLE]
    if not found:
        return "No warnings or errors in the hub's latest log." if not everything else "Empty."
    out = "\n".join(found[-max(1, count) :])
    return out if len(out) <= TEXT_LIMIT else "…" + out[-TEXT_LIMIT:]
