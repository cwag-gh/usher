"""The usher agent's memory file: made, edited, kept short."""

from __future__ import annotations

from pathlib import Path

import pytest

from usher import memory


def test_it_lives_beside_the_database_and_starts_with_its_headings(tmp_path: Path) -> None:
    assert memory.path_for(tmp_path / "usher.db") == tmp_path / "usher.memory.md"
    fresh = memory.seed()
    assert fresh.startswith("# Memory\n\n## Preferences\n\n## People\n")
    # The standing note it took the place of is its first preference.
    kept = memory.seed("When I ask for a task,\n start it directly.")
    assert "## Preferences\n\n- When I ask for a task, start it directly.\n\n## People" in kept
    path = tmp_path / "a" / "usher.memory.md"
    assert memory.read(path) is None
    memory.write(path, kept)
    assert memory.read(path) == kept
    assert [p.name for p in path.parent.iterdir()] == ["usher.memory.md"]  # no part left


def test_a_passage_is_changed_added_or_taken_out() -> None:
    text = memory.tidy("# Memory\n\n## People\n- Dana: data team.  \n\n## Projects\n")
    assert text == "# Memory\n\n## People\n- Dana: data team.\n\n## Projects\n"
    changed = memory.edit(text, "- Dana: data team.", "- Dana: data team lead.")
    assert "- Dana: data team lead.\n" in changed
    added = memory.edit(text, "", "- webapp: pins httpx 0.28.")
    assert added.endswith("## Projects\n- webapp: pins httpx 0.28.\n")
    assert memory.edit(added, "", "- webapp: pins httpx 0.28.") == added  # had it already
    # Whole lines: one that starts as another does is still new.
    assert memory.edit(added, "", "- webapp: pins httpx").endswith("- webapp: pins httpx\n")
    assert "Dana" not in memory.edit(text, "- Dana: data team.\n", "")
    with pytest.raises(ValueError, match="not in the memory as written"):
        memory.edit(text, "- Sam", "- Sam: new")
    with pytest.raises(ValueError, match="2 times"):
        memory.edit(text + "- Dana: data team.\n", "- Dana: data team.", "x")
    with pytest.raises(ValueError, match="Give old and new"):
        memory.edit(text, " ", "")
    assert memory.version(text) != memory.version(changed)


def test_the_agent_may_not_let_it_grow_past_its_limit() -> None:
    short, long = "x" * 100, "x" * (memory.LIMIT + 1)
    assert memory.too_long(short, "x" * memory.LIMIT) is None
    refused = memory.too_long(short, long)
    assert refused is not None and "Prune it first" in refused
    # One the user made long may still be cut, or kept as long.
    assert memory.too_long(long + "x", long) is None
    assert memory.too_long(long, long) is None


def test_a_line_added_goes_under_its_heading() -> None:
    """A preference added lands among the preferences, not after the last
    heading (Decisions); a heading it lacks is made at the end."""
    text = memory.seed("Short answers.")
    added = memory.edit(text, "", "- Dana leads the data team.", under="people")
    assert "## People\n\n- Dana leads the data team.\n\n## Projects" in added
    more = memory.edit(added, "", "- Plain words.", under="## Preferences")
    assert "## Preferences\n\n- Short answers.\n- Plain words.\n\n## People" in more
    assert more.endswith("## Decisions\n")  # nothing piled up under the last heading
    made = memory.add_under("# Memory\n", "Travel", "- Prefers trains.")
    assert made == "# Memory\n\n## Travel\n\n- Prefers trains.\n"
    # With no heading named, the end, as before.
    assert memory.edit(text, "", "- Last.").endswith("## Decisions\n- Last.\n")


def test_a_rewrite_must_start_from_the_memory_as_it_is() -> None:
    seen = memory.seed()
    assert memory.stale(memory.version(seen), seen) is None
    assert memory.stale(None, seen) is None  # it has seen none: nothing to undo
    edited = memory.edit(seen, "", "- The user's own line.", under="Preferences")
    why = memory.stale(memory.version(seen), edited)
    assert why is not None and "- The user's own line." in why
