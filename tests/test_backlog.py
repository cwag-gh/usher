"""Usher's backlog, as the usher agent reads it and files in it."""

from __future__ import annotations

import pytest

from usher import backlog
from usher.hub import HubError


def test_an_entry_goes_last_under_needs_a_decision() -> None:
    line = backlog.entry(" A  title. ", "their\nwords", "", "2026-12-04")
    assert line == '- **A title.** The user, 2026-12-04, in the usher agent\'s chat: "their words"'
    # After the section's last entry, before the blank line and the next heading.
    text = "## Needs a decision\n\nIntro.\n\n- **One.** x\n\n## Done\n"
    assert backlog.insert(text, "- new") == (
        "## Needs a decision\n\nIntro.\n\n- **One.** x\n- new\n\n## Done\n"
    )
    # A section with no entries yet: a list of its own, apart from the intro.
    assert backlog.insert("## Needs a decision\n\nIntro.\n\n## Done\n", "- new") == (
        "## Needs a decision\n\nIntro.\n\n- new\n\n## Done\n"
    )
    # The last section in the file, with no blank line to end it.
    assert backlog.insert("## Needs a decision\n- **One.** x", "- new") == (
        "## Needs a decision\n- **One.** x\n- new\n"
    )


def test_what_cannot_be_filed() -> None:
    with pytest.raises(HubError, match='no "Needs a decision" section'):
        backlog.insert("# Backlog\n", "- new")
    with pytest.raises(HubError, match="needs a title"):
        backlog.entry(" . ", "words", "", "2026-12-04")
    with pytest.raises(HubError, match="quotes what the user said"):
        backlog.entry("Title", " ", "", "2026-12-04")


def test_the_outline_cuts_done_to_its_titles() -> None:
    text = "# Backlog\n\n## Up next\n\n- **Next.** a\n\n## Done\n\n- **Old.** b\n- **Older.** c\n"
    assert backlog.outline(text) == (
        "# Backlog\n\n## Up next\n\n- **Next.** a\n\n## Done (titles only)\n\n- Old.\n- Older.\n"
    )
    assert backlog.outline("# Backlog\n") == "# Backlog\n"
