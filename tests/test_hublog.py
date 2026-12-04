"""The hub's log in a file, as the usher agent reads it."""

from __future__ import annotations

import logging
from pathlib import Path

from usher import hublog

LOG = """\
ing cut off by reading from the middle
2026-12-04 09:00:00,001 INFO usher: started
2026-12-04 09:00:01,002 WARNING usher.hub: webapp: something odd
2026-12-04 09:00:02,003 ERROR usher.usher_agent: the usher agent failed
Traceback (most recent call last):
  File "x.py", line 1, in <module>
ValueError: boom
2026-12-04 09:00:03,004 INFO usher.update: asking the supervisor
"""


def test_it_reads_the_latest_warnings_and_errors_with_their_tracebacks(tmp_path: Path) -> None:
    path = tmp_path / "hub.log"
    path.write_text(LOG)
    trouble = LOG.splitlines()[2:7]
    assert hublog.read(path, 40, everything=False) == "\n".join(trouble)
    assert hublog.read(path, 1, everything=False) == "\n".join(trouble[1:])
    assert hublog.read(path, 40, everything=True) == "\n".join(LOG.splitlines()[1:])
    path.write_text(LOG.splitlines()[1] + "\n")
    assert hublog.read(path, 40, everything=False) == (
        "No warnings or errors in the hub's latest log."
    )
    assert hublog.read(tmp_path / "missing.log", 40, everything=False) == (
        "This hub keeps no log file."
    )
    assert hublog.read(None, 40, everything=False) == "This hub keeps no log file."


def test_the_hub_keeps_its_log_in_a_file(tmp_path: Path) -> None:
    path = tmp_path / "relays" / "hub.log"
    root = logging.getLogger()
    before = list(root.handlers)
    hublog.attach(path)
    try:
        logging.getLogger("usher.test").warning("kept: %s", "this")
    finally:
        for handler in root.handlers[len(before) :]:
            root.removeHandler(handler)
            handler.close()
    assert "WARNING usher.test: kept: this" in hublog.read(path, 40, everything=False)
