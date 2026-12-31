from __future__ import annotations

import asyncio
import json
import subprocess
import time
from dataclasses import replace
from pathlib import Path

import pytest

from usher import views
from usher.agent import TranscriptMessage, read_transcript
from usher.cards import CardState, Kind, RunState
from usher.db import CardRow, ProjectRow

from conftest import Transcript


def test_markdown_renders_and_escapes_raw_html() -> None:
    html = views.markdown("**bold** <script>alert(1)</script>\n\n| a |\n|---|\n| 1 |")
    assert "<strong>bold</strong>" in html
    assert "<script>" not in html
    assert "<table>" in html


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(5, "just now"), (125, "2 min ago"), (7300, "2 h ago"), (200000, "2 d ago")],
)
def test_ago(seconds: int, expected: str) -> None:
    assert views.ago(1000.0, now=1000.0 + seconds) == expected
    assert views.ago(None) == "never"


def test_a_new_project_gets_the_colour_fewest_have() -> None:
    taken: list[int] = []
    for _ in views.PROJECT_HUES:
        taken.append(views.free_colour(taken))
    assert taken == list(range(len(views.PROJECT_HUES)))  # eight never share one
    assert views.free_colour(taken) == 0  # then they repeat, from the first
    assert views.free_colour([0, 1, 3]) == 2  # one let go of is used again
    assert views.free_colour([0, 0, 1, 2, 3, 4, 5, 6, 7, 1]) == 2
    assert [views.hue(c) for c in (None, 0, 3, 8)] == [
        views.PROJECT_HUES[0],
        views.PROJECT_HUES[0],
        views.PROJECT_HUES[3],
        views.PROJECT_HUES[0],
    ]


def test_old_cards_keep_the_title_they_were_done_with() -> None:
    def card(id: int, project: str, at: float) -> CardRow:
        return CardRow(
            id, project, Kind.REPLY, "Done.\n\nMore.", CardState.CLOSED, None, at - 5, None, at
        )

    titles = {"alpha": [(10.0, "First work"), (20.0, "Second work")]}
    found = views.old_cards(
        [card(3, "alpha", 25.0), card(2, "alpha", 15.0), card(1, "alpha-x", 5.0)],
        {"alpha-x": "alpha"},
        titles,
    )
    assert [(o.card.id, o.repo, o.title, o.at) for o in found] == [
        (3, "alpha", "Second work", 25.0),
        (2, "alpha", "First work", 15.0),
        (1, "alpha", None, 5.0),  # a task's card is named by its repo
    ]
    assert found[0].first_line == "Done."


def test_day_and_hour() -> None:
    noon = time.mktime((2026, 12, 1, 12, 0, 0, 0, 0, -1))
    assert views.day(noon, now=noon + 3600) == "Today"
    assert views.day(noon - 86400, now=noon) == "Yesterday"
    assert views.day(noon - 3 * 86400, now=noon) == "Saturday 28 November 2026"
    assert views.hour(noon) == "12:00"
    # A time to come: the hour today, with the weekday on another day.
    assert views.when(noon + 3600, now=noon) == "13:00"
    assert views.when(noon + 86400, now=noon) == "Wed 12:00"


def test_a_card_is_found_in_the_turn_it_came_from() -> None:
    out = views.entries(
        [
            ("user", "first"),
            ("assistant", [{"type": "text", "text": "Done with the first."}]),
            ("user", "second"),
            ("assistant", [{"type": "text", "text": "Done with the second."}]),
        ],
        Path("/repo"),
    )
    turns = views.turns(out)
    assert views.card_turn(turns, "Done with the first.") == 0
    assert views.card_turn(turns, "Done with the second.\n\nAnd more.") is None
    assert views.card_turn(turns, "Done with the second.") == 1
    assert views.card_turn(turns, "The turn ended with an error.") is None


def test_takeover_command() -> None:
    assert views.takeover_command(Path("/a b"), "s-1") == "cd '/a b' && claude --resume s-1"
    assert views.takeover_command(Path("/a"), None) is None


def test_ghostty_runs_the_takeover_in_a_login_shell() -> None:
    assert views.ghostty_argv(Path("/a b"), "s-1", "/bin/zsh") == [
        "open",
        "-na",
        "Ghostty",
        "--args",
        "-e",
        "/bin/zsh",
        "-lic",
        "cd '/a b' && claude --resume s-1; exec /bin/zsh -l",
    ]


@pytest.mark.anyio
async def test_git_gui_opens_in_the_checkout_and_says_why_it_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(views, "GUI_START", 0.2)
    monkeypatch.setattr(views, "GIT_GUI", ("sh", "-c", "pwd > where.txt; sleep 0.4"))
    assert await views.open_git_gui(tmp_path) is None  # still running: it opened
    assert (tmp_path / "where.txt").read_text().strip() == str(tmp_path)
    await asyncio.gather(*views._guis)  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(
        views, "GIT_GUI", ("sh", "-c", "echo \"'gui' is not a git command\" >&2; exit 1")
    )
    assert await views.open_git_gui(tmp_path) == "'gui' is not a git command"
    monkeypatch.setattr(views, "GIT_GUI", ("true",))
    assert await views.open_git_gui(tmp_path) is None  # done at once, and fine


def _git(repo: Path, *args: str) -> None:
    config = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "-C", str(repo), *config, *args], check=True, capture_output=True)


@pytest.mark.anyio
async def test_diff_shows_the_branch_since_it_left_main(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("one\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "start")
    d = await views.git_diff(repo)
    # On main with no upstream and nothing changed, there is nothing to show.
    assert (d.branch, d.base, d.commits, d.files, d.error) == ("main", None, [], [], None)

    _git(repo, "switch", "-qc", "work")
    (repo / "a.txt").write_text("two\n")
    _git(repo, "commit", "-qam", "change a")
    (repo / "a.txt").write_text("three\n")  # not committed, on top
    (repo / "b.txt").write_text("new\nfile\n")  # untracked
    d = await views.git_diff(repo)
    assert (d.branch, d.base) == ("work", "main")
    assert [c.split(" ", 1)[1] for c in d.commits] == ["change a"]
    a, b = d.files
    # One diff since main, committed or not.
    assert (a.path, a.added, a.removed, a.uncommitted) == ("a.txt", 1, 1, True)
    assert a.tags == ["not committed"]
    assert [line.text for line in a.lines[1:]] == ["-one", "+three"]
    assert (b.path, b.added, b.tags) == ("b.txt", 2, ["not tracked"])
    assert b.lines == [views.DiffLine("add", "+new", 1), views.DiffLine("add", "+file", 2)]
    assert (d.added, d.removed) == (3, 1)

    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "add b")
    [a, b] = (await views.git_diff(repo)).files
    assert (a.tags, b.tags) == ([], ["new"])


@pytest.mark.anyio
async def test_diff_outside_a_repo_says_so(tmp_path: Path) -> None:
    d = await views.git_diff(tmp_path)
    assert d.error is not None and "not a git repository" in d.error


def _body(tool: str, tool_input: dict[str, object], rules: list[str] | None = None) -> str:
    return json.dumps({"tool_name": tool, "tool_input": tool_input, "rules": rules or []})


@pytest.mark.parametrize(
    ("body", "shape", "label", "text"),
    [
        (_body("Bash", {"command": "ls -la", "description": "List"}), "command", "List", "ls -la"),
        (
            _body("Edit", {"file_path": "/f.py", "old_string": "a = 1", "new_string": "a = 2"}),
            "diff",
            "/f.py",
            "@@ -1 +1 @@\n-a = 1\n+a = 2",
        ),
        (_body("Write", {"file_path": "/n.txt", "content": "hi"}), "file", "/n.txt", "hi"),
        (_body("WebFetch", {"url": "https://x"}), "input", "", '{\n  "url": "https://x"\n}'),
    ],
)
def test_permission_view(body: str, shape: str, label: str, text: str) -> None:
    view = views.permission_view(body)
    assert (view.shape, view.label, view.text) == (shape, label, text)


def _use(id: str, name: str, **tool_input: object) -> dict[str, object]:
    return {"type": "tool_use", "id": id, "name": name, "input": tool_input}


def _result(id: str, text: str, is_error: bool = False) -> dict[str, object]:
    content = [{"type": "text", "text": text}]
    return {"type": "tool_result", "tool_use_id": id, "content": content, "is_error": is_error}


def test_a_transcript_is_read_again_only_once_it_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An open overview row asks for its history every 5 seconds: an
    unchanged transcript is not read and parsed again each time."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    session_id = "11503b56-6e24-4b7a-a771-b8b2d81a068f"
    path = tmp_path / "projects" / "-repo" / f"{session_id}.jsonl"
    path.parent.mkdir(parents=True)
    reads: list[Path] = []
    real = views.read_transcript

    def counted(p: Path) -> list[TranscriptMessage]:
        reads.append(p)
        return real(p)

    monkeypatch.setattr(views, "read_transcript", counted)

    def line(uuid: str, parent: str | None, text: str) -> str:
        message = {"role": "user", "content": text}
        entry = {"type": "user", "uuid": uuid, "parentUuid": parent, "sessionId": session_id}
        return json.dumps({**entry, "message": message}) + "\n"

    path.write_text(line("u1", None, "hello"))
    first = views.transcript(session_id, tmp_path)
    assert first == views.transcript(session_id, tmp_path) == [views.Said("user", "hello")]
    assert len(reads) == 1
    first.clear()  # a caller's list is its own
    assert len(views.transcript(session_id, tmp_path)) == 1

    with path.open("a") as f:
        f.write(line("u2", "u1", "again"))
    assert [
        e.text for e in views.transcript(session_id, tmp_path) if isinstance(e, views.Said)
    ] == [
        "hello",
        "again",
    ]
    assert len(reads) == 2

    # A live page may get the read of a moment ago while the file grows, for
    # as long as reading took READ_SHARE times over; nothing else does.
    monkeypatch.setattr(views, "READ_SHARE", 1e9)
    with path.open("a") as f:
        f.write(line("u3", "u2", "third"))
    assert len(views.transcript(session_id, tmp_path, live=True)) == 2
    assert len(reads) == 2
    assert len(views.transcript(session_id, tmp_path)) == 3
    assert len(reads) == 3

    # A line the CLI is still writing, cut in the middle of a character, is
    # left for the next read, and does not fail this one.
    with path.open("ab") as f:
        f.write(b'{"type": "user", "message": {"content": "caf' + "é".encode()[:1])
    assert len(views.transcript(session_id, tmp_path)) == 3
    assert views.transcript("6f1c7f9e-0000-4000-8000-000000000000", tmp_path) == []


def told(path: Path) -> list[tuple[str, list[str]]]:
    """A transcript's turns: what you said, and each step in a word or two."""

    def step(e: views.Entry) -> str:
        if isinstance(e, views.Compaction):
            return "compacted: " + e.summary.rsplit(". ", 1)[-1]
        return f"{e.role}: {e.text}" if isinstance(e, views.Said) else f"tool: {e.result}"

    contents = [(m.type, m.message["content"]) for m in read_transcript(path)]
    turns = views.turns(views.entries(contents, Path("/repo")))
    return [(t.asked.text if t.asked else "", [step(e) for e in t.steps]) for t in turns]


def test_a_compacted_transcript_has_what_came_before(tmp_path: Path) -> None:
    """The CLI compacts in the middle of a turn: the turns before it are
    there, the turn goes on past it, and the messages it kept for the model
    show once. A subagent's messages and a branch left behind stay out."""
    t = Transcript(tmp_path / "s.jsonl", "s")
    t.add("user", "one")
    fork = t.add("assistant", "did one")
    t.add("user", "taken back")
    t.add("assistant", "did what was taken back")
    t.add("user", "two", parentUuid=fork)
    call = t.write("assistant", message={"content": [_use("t1", "Bash", command="make")]})
    t.add("assistant", "a subagent's words", isSidechain=True)
    t.write("user", message={"content": [_result("t1", "made")]}, parentUuid=call)
    t.compact("Kept two.", kept=2, auto=True)
    t.add("assistant", "did two")
    t.add("user", "three")
    t.add("assistant", "did three")
    assert told(t.path) == [
        ("one", ["assistant: did one"]),
        ("two", ["tool: made", "compacted: Kept two.", "assistant: did two"]),
        ("three", ["assistant: did three"]),
    ]


def test_a_transcript_compacted_twice(tmp_path: Path) -> None:
    """Both by `/compact`, as Usher sends it to an idle session: each is one
    step at the end of the turn before it, and the command does not show."""
    t = Transcript(tmp_path / "s.jsonl", "s")
    for n, word in enumerate(("one", "two"), 1):
        t.add("user", word)
        t.add("assistant", f"did {word}")
        t.compact(f"Summary {n}.", kept=1)
    assert told(t.path) == [
        ("one", ["assistant: did one", "compacted: Summary 1."]),
        ("two", ["assistant: did two", "compacted: Summary 2."]),
    ]
    t.add("user", "three")
    assert told(t.path)[2:] == [("three", [])]
    # The same words pasted by you are no compaction, nor hidden.
    t.add("user", "<local-command-stdout>Compacted </local-command-stdout>")
    assert told(t.path)[2:] == [
        ("three", ["note: <local-command-stdout>Compacted </local-command-stdout>"])
    ]

    # A boundary whose entry before it is not in the file starts the history.
    whole = t.path.read_text().splitlines(keepends=True)
    t.path.write_text("".join(whole[2:]))
    assert [asked for asked, _ in told(t.path)] == ["", "two", "three"]


def test_a_card_answered_before_a_compaction_is_not_shown_twice() -> None:
    you, done = views.Said("user", "go"), views.Said("assistant", "Done.")
    line = views.Compaction("Summary.")
    [turn] = views.session_turns([you, done, line, line], reply="Done.")
    assert turn.steps == [line, line]
    [turn] = views.session_turns([you, line], reply="Done.")
    assert turn.steps == [line]


def test_transcript_folds_each_result_into_its_call() -> None:
    contents: list[tuple[str, object]] = [
        ("user", "hello"),
        (
            "assistant",
            [
                {"type": "thinking", "thinking": "hmm"},
                {"type": "text", "text": "Running it."},
                _use("t1", "Bash", command="ls  -la\n| head", description="List"),
                _use("t2", "Read", file_path="/repo/src/a.py"),
            ],
        ),
        ("user", [_result("t1", "x" * 5000), _result("t2", "no such file", is_error=True)]),
        ("assistant", [_use("t3", "Grep", pattern="def main")]),
    ]
    out = views.entries(contents, Path("/repo"))
    assert out[0] == views.Said("user", "hello")
    assert out[1] == views.Said("assistant", "Running it.")
    bash, read, grep = out[2:]
    assert isinstance(bash, views.ToolCall)
    assert isinstance(read, views.ToolCall)
    assert isinstance(grep, views.ToolCall)
    assert (bash.name, bash.summary, bash.detail) == ("Bash", "ls -la | head", "ls  -la\n| head")
    assert bash.result is not None and bash.result.endswith("(1000 more characters)")
    assert not bash.failed
    assert (read.summary, read.result, read.failed) == ("src/a.py", "no such file", True)
    assert read.file == "/repo/src/a.py"  # the path as given, to tell where work happens
    assert (grep.summary, grep.result) == ("def main", None)  # still waiting for its result


def _edit(path: str, tool: str = "Edit", failed: bool = False) -> views.ToolCall:
    return views.ToolCall(tool, path, "", "ok", failed=failed, file=path)


def test_changes_show_where_the_session_last_edited_a_file() -> None:
    main, nested, beside = Path("/r/main"), Path("/r/main/.claude/worktrees/w"), Path("/r/wt")
    checkouts = [main, nested, beside]
    said: list[views.Entry] = [
        _edit("/r/main/a.py"),
        _edit("/r/main/.claude/worktrees/w/b.py", tool="Write"),  # the inner checkout's
        _edit("/r/wt/c.py"),
        _edit("/r/main/d.py", failed=True),  # an edit that failed changed nothing
        _edit("/tmp/msg.txt"),  # outside every checkout
        views.ToolCall("Read", "/r/main/e.py", "", "ok", file="/r/main/e.py"),  # not an edit
    ]
    assert views.edited_in(said, checkouts) == [beside, nested, main]

    place = views.place_for_changes(main, checkouts, said)
    assert place == views.Place(beside, main, [main, nested], guessed=True)
    place = views.place_for_changes(main, checkouts, said, asked="/r/main")
    assert place == views.Place(main, main, [beside, nested], guessed=False)
    assert views.place_for_changes(main, checkouts, said, asked="/etc") is None
    # A session that edits only in its own checkout, or not at all, shows its own.
    assert views.place_for_changes(main, checkouts, [_edit("/r/main/a.py")]) == views.Place(
        main, main, [], guessed=False
    )
    assert views.place_for_changes(main, [], []) == views.Place(main, main, [], guessed=False)


def test_home_path() -> None:
    assert views.home_path(Path.home() / "dev" / "x") == "~/dev/x"
    assert views.home_path(Path("/etc/x")) == "/etc/x"


def test_the_transcript_notes_a_messages_images() -> None:
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": ""}}
    contents: list[tuple[str, object]] = [
        ("user", [image, {"type": "text", "text": "what is wrong here?"}]),
        ("assistant", [{"type": "text", "text": "The margin."}]),
        ("user", [image, image]),
    ]
    out = views.entries(contents, Path("/repo"))
    assert out == [
        views.Said("user", "what is wrong here? [1 image]"),
        views.Said("assistant", "The margin."),
        views.Said("user", "[2 images]"),
    ]
    assert len(views.turns(out)) == 2  # an image alone still starts a turn


def test_text_the_cli_adds_is_a_note_and_starts_no_turn() -> None:
    contents: list[tuple[str, object]] = [
        ("user", "review it"),
        ("assistant", [{"type": "text", "text": "Started two reviewers."}]),
        ("user", "<task-notification>\n<task-id>a1</task-id> done</task-notification>"),
        ("user", [{"type": "text", "text": "[Request interrupted by user]"}]),
        ("assistant", [{"type": "text", "text": "Both reviews are in."}]),
    ]
    out = views.entries(contents, Path("/repo"))
    assert [e.role for e in out if isinstance(e, views.Said)] == [
        "user",
        "assistant",
        "note",
        "note",
        "assistant",
    ]
    [turn] = views.turns(out)
    assert turn.asked == views.Said("user", "review it")
    talk = views.conversation(views.session_turns(out, reply="Both reviews are in."))
    assert talk.shown[-1].asked == views.Said("user", "review it")


def test_the_transcript_leaves_out_the_replies_an_agent_offers() -> None:
    """The comment with an agent's likely answers is its card's buttons, not
    words to show; in your own message it is what you wrote. A turn whose
    last words are its card's still leaves them out, shown on the card."""
    offers = "Merge it?\n\n<!-- replies\n- Yes\n-->"
    contents: list[tuple[str, object]] = [
        ("user", "<!-- replies\n- mine\n-->"),
        ("assistant", [{"type": "text", "text": offers}]),
        ("assistant", "<!-- replies\n- a comment alone\n-->"),
    ]
    out = views.entries(contents, Path("/repo"))
    assert out == [
        views.Said("user", "<!-- replies\n- mine\n-->"),
        views.Said("assistant", "Merge it?"),
    ]
    [turn] = views.session_turns(out, reply="Merge it?")
    assert turn.steps == []


@pytest.mark.anyio
async def test_diff_compares_with_the_base_the_branch_left_last(tmp_path: Path) -> None:
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(upstream, "init", "-q", "-b", "main")
    (upstream / "a.txt").write_text("one\n")
    _git(upstream, "add", ".")
    _git(upstream, "commit", "-qm", "start")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(upstream), str(clone))
    # Upstream moves on; the clone fetches it, but its local main stays behind.
    (upstream / "b.txt").write_text("upstream\n")
    _git(upstream, "add", ".")
    _git(upstream, "commit", "-qm", "upstream work")
    _git(clone, "fetch", "-q")
    _git(clone, "switch", "-qc", "work", "origin/main")
    (clone / "c.txt").write_text("mine\n")
    _git(clone, "add", ".")
    _git(clone, "commit", "-qm", "my work")
    d = await views.git_diff(clone)
    assert d.base == "origin/main"
    assert [c.split(" ", 1)[1] for c in d.commits] == ["my work"]  # not "upstream work"


def test_a_diffs_lines_are_numbered_as_the_file_is_now_and_removed_ones_as_it_was() -> None:
    text = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n"
        "@@ -3,3 +3,4 @@ def f():\n one\n-two\n+2\n+2.5\n three\n"
        "@@ -20 +21 @@\n-old\n+new\n\\ No newline at end of file\n"
    )
    [f] = views.parse_diff(text)
    assert [(line.kind, line.number) for line in f.lines] == [
        ("hunk", None),
        ("", 3),
        ("del", 4),
        ("add", 4),
        ("add", 5),
        ("", 6),
        ("hunk", None),
        ("del", 20),
        ("add", 21),
        ("meta", None),
    ]


@pytest.mark.anyio
async def test_diff_of_a_repo_with_no_commits(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "a.txt").write_text("new\n")
    d = await views.git_diff(tmp_path)
    assert (d.branch, d.base, d.commits, d.error) == ("(no commits yet)", None, [], None)
    assert d.files == [
        views.FileDiff(
            "a.txt",
            added=1,
            note="not tracked",
            uncommitted=True,
            lines=[views.DiffLine("add", "+new", 1)],
        )
    ]


def test_a_diff_is_split_into_files() -> None:
    diff = "\n".join(
        [
            "diff --git a/src/old name.py b/src/new name.py",
            "similarity index 90%",
            "rename from src/old name.py",
            "rename to src/new name.py",
            "--- a/src/old name.py\t",
            "+++ b/src/new name.py\t",
            "@@ -1,3 +1,3 @@ def f():",
            " keep",
            "---- a removed rule",
            "+++ an added line",
            "\\ No newline at end of file",
            "diff --git a/a b/c b/a b/c",
            "new file mode 100755",
            "Binary files /dev/null and b/a b/c differ",
            "diff --git a/gone.txt b/gone.txt",
            "deleted file mode 100644",
            "--- a/gone.txt",
            "+++ /dev/null",
            "@@ -1 +0,0 @@",
            "-bye",
            "",
        ]
    )
    renamed, binary, gone = views.parse_diff(diff)
    assert (renamed.path, renamed.note, renamed.old_path) == (
        "src/new name.py",
        "renamed",
        "src/old name.py",
    )
    assert (renamed.added, renamed.removed) == (1, 1)
    assert [line.kind for line in renamed.lines] == ["hunk", "", "del", "add", "meta"]
    assert (binary.path, binary.note, binary.lines) == ("a b/c", "new, binary", [])
    assert (gone.path, gone.note, gone.removed) == ("gone.txt", "deleted", 1)


def _tree(paths: list[str]) -> list[str]:
    """The list of changes drawn as text: a line a row, two spaces a level."""
    files = [views.FileDiff(p) for p in paths]
    return [
        "  " * r.depth + (f"{r.name} #{r.number}" if r.file else r.name)
        for r in views.file_tree(files)
    ]


def test_the_list_of_changes_is_a_file_tree() -> None:
    """Each folder once, in full, with its files under it by name; a chain of
    folders holding nothing but the next is one line. In a folder its folders
    come first, then its files, so the top of the repo's files come last. A
    file keeps its place in the list given, which its diff's anchor names."""
    handlers = "services/payments/src/payments/api/handlers"
    assert _tree([f"{handlers}/refund.py", f"{handlers}/charge.py"]) == [
        "services/payments/src/payments/api/handlers/",
        "  charge.py #2",
        "  refund.py #1",
    ]
    assert _tree(
        [
            "README.md",
            "src/usher/views.py",
            "src/usher/templates/_changes.html",
            "src/usher/static/usher.css",
            "tests/test_views.py",
            "docs/a/b/c.md",
            "docs/a/d.md",
        ]
    ) == [
        "docs/a/",
        "  b/",
        "    c.md #6",
        "  d.md #7",
        "src/usher/",
        "  static/",
        "    usher.css #4",
        "  templates/",
        "    _changes.html #3",
        "  views.py #2",
        "tests/",
        "  test_views.py #5",
        "README.md #1",
    ]
    assert _tree(["a.txt"]) == ["a.txt #1"]
    assert _tree([]) == []
    rows = views.file_tree([views.FileDiff("docs/a/b/c.md")])
    assert [(r.name, r.path) for r in rows] == [
        ("docs/a/b/", "docs/a/b/"),
        ("c.md", "docs/a/b/c.md"),
    ]


@pytest.mark.anyio
async def test_the_diffs_come_in_the_lists_order(tmp_path: Path) -> None:
    """Tracked and untracked files alike, so the list can mark the diff in
    view by its place."""
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    for name in ("z.txt", "src/b.py"):
        (repo / name).write_text("one\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "start")
    for name in ("z.txt", "src/b.py"):
        (repo / name).write_text("two\n")
    (repo / "a.txt").write_text("new\n")  # untracked
    (repo / "src" / "a.py").write_text("new\n")  # untracked
    d = await views.git_diff(repo)
    assert [f.path for f in d.files] == ["src/a.py", "src/b.py", "a.txt", "z.txt"]
    assert [r.number for r in d.tree if r.file] == [1, 2, 3, 4]


@pytest.mark.anyio
async def test_a_long_diff_is_cut_but_counted_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(views, "DIFF_LINE_LIMIT", 4)
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "a.txt").write_text("1\n2\n3\n")
    (tmp_path / "b.txt").write_text("4\n5\n")
    a, b = (await views.git_diff(tmp_path)).files
    assert (len(a.lines), a.left_out, a.added) == (3, 0, 3)
    assert (len(b.lines), b.left_out, b.added) == (1, 1, 2)
    # One big file no longer leaves the files after it with nothing shown.
    monkeypatch.setattr(views, "FILE_LINE_LIMIT", 2)
    a, b = (await views.git_diff(tmp_path)).files
    assert (len(a.lines), a.left_out) == (2, 1)
    assert (len(b.lines), b.left_out) == (2, 0)
    # A file on a page of its own is cut much later.
    d = await views.git_diff(tmp_path, only="a.txt")
    assert ([f.path for f in d.files], d.only) == (["a.txt"], "a.txt")
    assert (len(d.files[0].lines), d.files[0].left_out) == (3, 0)
    monkeypatch.setattr(views, "UNTRACKED_LISTED", 1)
    d = await views.git_diff(tmp_path)
    assert ([f.path for f in d.files], d.unlisted) == (["a.txt"], 1)


def test_the_files_a_reply_links_to_are_project_files_only(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "docs").mkdir(parents=True)
    (root / "BACKLOG.md").write_text("# Backlog\n")
    (root / "docs" / "plan.md").write_text("plan\n")
    (tmp_path / "secret.txt").write_text("not the project's\n")
    body = (
        "See [the backlog](BACKLOG.md), [the plan](docs/plan.md#steps), [again](BACKLOG.md), "
        "[a site](https://example.com/BACKLOG.md), [up and out](../secret.txt), "
        f"[outside]({tmp_path / 'secret.txt'}), [missing](nope.md), [here](#top) "
        f"and [the plan again]({root / 'docs' / 'plan.md'})."
    )
    found = views.linked_files(body, root)
    assert [(href, path.relative_to(root.resolve()).as_posix()) for href, path in found] == [
        ("BACKLOG.md", "BACKLOG.md"),
        ("docs/plan.md#steps", "docs/plan.md"),
    ]


def test_a_linked_file_is_rendered_shown_or_explained(tmp_path: Path) -> None:
    (tmp_path / "a.md").write_text("# Title\n\n**bold** <b>raw</b><script>alert(1)</script>")
    (tmp_path / "b.txt").write_text("plain <b>")
    (tmp_path / "c.bin").write_bytes(b"\xff\xfe\x00bad")
    (tmp_path / "d.md").write_text("x" * (views.ARTIFACT_LIMIT + 1))
    md = views.read_artifact(tmp_path / "a.md", tmp_path, "a.md")
    assert (md.href, md.path) == ("a.md", "a.md")
    assert md.html is not None and "<strong>bold</strong>" in md.html
    # A file's raw HTML is drawn, as GitHub draws it, with nothing that runs.
    assert "<b>raw</b>" in md.html and "script" not in md.html
    assert views.read_artifact(tmp_path / "b.txt", tmp_path).text == "plain <b>"
    assert views.read_artifact(tmp_path / "c.bin", tmp_path).note == "Not a text file."
    assert "Too large" in views.read_artifact(tmp_path / "d.md", tmp_path).note
    # A sound is not read: the page plays it from the file, however long.
    (tmp_path / "e.WAV").write_bytes(b"RIFF" + b"\x00" * (views.ARTIFACT_LIMIT + 1))
    assert views.read_artifact(tmp_path / "e.WAV", tmp_path) == views.Artifact(
        "", "e.WAV", audio="audio/wav"
    )
    assert views.audio_type(Path("x.aiff")) is None


def test_an_image_is_shown_and_a_markdown_files_images_come_from_the_project(
    tmp_path: Path,
) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "shot.PNG").write_bytes(b"\x89PNG" + b"\x00" * views.ARTIFACT_LIMIT)
    # An image is not read, however large: the page shows it from the file.
    assert views.read_artifact(tmp_path / "docs" / "shot.PNG", tmp_path) == views.Artifact(
        "", "docs/shot.PNG", image="image/png"
    )
    assert views.media_type(Path("x.svg")) == "image/svg+xml"  # served with MEDIA_POLICY
    # A Markdown file's images name files beside it, which the page is not,
    # in Markdown or in raw HTML.
    (tmp_path / "docs" / "guide.md").write_text(
        "![The overview](shot.PNG) and ![again](../docs/shot.PNG)\n\n"
        "![web](https://example.com/a.png) ![gone](missing.png) ![out](../../x.png)\n\n"
        '<img src="shot.PNG" width="300" onerror="alert(1)">\n'
    )
    md = views.read_artifact(tmp_path / "docs" / "guide.md", tmp_path, project="alpha")
    assert md.html is not None
    assert md.html.count('src="/projects/alpha/media?path=docs/shot.PNG"') == 3
    assert 'width="300"' in md.html and "onerror" not in md.html
    for left in ("https://example.com/a.png", "missing.png", "../../x.png"):
        assert f'src="{left}"' in md.html


def test_markdown_is_githubs() -> None:
    """Task lists, alerts, footnotes, bare web links and code in colour, as
    GitHub draws them; an agent's raw HTML shown as text; and ids kept apart
    from the page's own."""
    html = views.markdown(
        "# Card\n\nSee [the top](#card) and https://example.com, not readme.md.\n\n"
        "- [x] done\n- [ ] to do\n\n> [!WARNING]\n> Careful.\n\n"
        "A note[^1], ~~gone~~, ~30 s and <b>this</b>.\n\n[^1]: The note.\n\n"
        "```python\ndef f():\n    return 1\n```\n"
    )
    assert '<h1 id="md-card">Card</h1>' in html and '<a href="#md-card">the top</a>' in html
    assert '<a href="https://example.com">https://example.com</a>' in html
    assert "not readme.md." in html  # a file's name is not a web address
    box = '<input class="task-list-item-checkbox" disabled="disabled" type="checkbox"'
    assert f'{box} checked=""> done' in html and f"{box}> to do" in html
    assert '<div class="markdown-alert markdown-alert-warning">' in html
    assert 'href="#md-fn1"' in html and 'id="md-fn1"' in html
    assert "<s>gone</s>" in html and "~30 s" in html
    assert "&lt;b&gt;this&lt;/b&gt;" in html
    assert '<span class="hl-k">def</span>' in html and '<span class="hl-nf">f</span>' in html


def test_a_message_draws_sub_sup_and_br() -> None:
    drawn = views.markdown("K<sub>t</sub> and x<sup>2</sup>, one<br>two")
    assert drawn == "<p>K<sub>t</sub> and x<sup>2</sup>, one<br>\ntwo</p>\n"
    # One in the other, one with Markdown in it, and an empty one.
    assert "x<sub>i<sup>2</sup></sub>" in views.markdown("x<sub>i<sup>2</sup></sub>")
    assert "x<sub>i<sub>j</sub></sub>" in views.markdown("x<sub>i<sub>j</sub></sub>")
    assert "x<sub><em>i</em></sub>" in views.markdown("x<sub>*i*</sub>")
    assert "x<sub></sub>y" in views.markdown("x<sub></sub>y")


def test_sub_and_sup_are_drawn_inside_other_markdown() -> None:
    html = views.markdown(
        "## The K<sub>t</sub> fit\n\n"
        "**K<sub>v</sub>**, [K<sub>e</sub>](https://example.com) and ~~K<sub>s</sub>~~\n\n"
        "| K<sub>a</sub> | b |\n|---|---|\n| m<sup>2</sup> | one<br>two |\n"
    )
    assert '<h2 id="md-the-kt-fit">The K<sub>t</sub> fit</h2>' in html
    assert "<strong>K<sub>v</sub></strong>" in html
    assert '<a href="https://example.com">K<sub>e</sub></a>' in html
    assert "<s>K<sub>s</sub></s>" in html
    assert "<th>K<sub>a</sub></th>" in html and "<td>m<sup>2</sup></td>" in html
    assert "<td>one<br>\ntwo</td>" in html


@pytest.mark.parametrize(
    "text",
    [
        "<script>alert(1)</script>",
        "<sub><script>alert(1)</script>",
        '<sub class="x">a',
        '<sub onclick="alert(1)">a</sub>',
        "<sub >a</sub>",
        "<SUB>a</SUB>",
        '<br class="x">',
        "<b>a</b>",
        "a <sub>b",
        "a </sub> b",
        "</sup>a<sup>",
        "<sub>a</sup>",
        "\\<sub>a</sub>",
    ],
)
def test_any_other_tag_and_a_stray_one_stay_text(text: str) -> None:
    html = views.markdown(f"{text} and **bold**\n\nNext.")
    shown = text.removeprefix("\\").replace("<", "&lt;").replace(">", "&gt;")
    # As written, and what comes after it as it would be without it.
    assert html == f"<p>{shown} and <strong>bold</strong></p>\n<p>Next.</p>\n"


def test_a_stray_tag_beside_a_pair_and_tags_that_cross() -> None:
    assert views.markdown("<sub>a <sub>b</sub>") == "<p>&lt;sub&gt;a <sub>b</sub></p>\n"
    assert views.markdown("<sub>a</sub> b</sub>") == "<p><sub>a</sub> b&lt;/sub&gt;</p>\n"
    # Whichever closes first is the pair; the other's halves stay as written.
    assert views.markdown("<sub>a<sup>b</sub>c</sup>") == (
        "<p><sub>a&lt;sup&gt;b</sub>c&lt;/sup&gt;</p>\n"
    )
    assert views.markdown("*a <sub>b* c</sub>") == "<p><em>a &lt;sub&gt;b</em> c&lt;/sub&gt;</p>\n"
    assert views.markdown("<sub>[a</sub>](x)") == (
        '<p>&lt;sub&gt;<a href="x">a&lt;/sub&gt;</a></p>\n'
    )


def test_sub_sup_and_br_in_code_show_as_written() -> None:
    written = "K&lt;sub&gt;t&lt;/sub&gt;&lt;br&gt;"
    assert f"<code>{written}</code>" in views.markdown("`K<sub>t</sub><br>`")
    assert f"<code>{written}\n</code>" in views.markdown("```\nK<sub>t</sub><br>\n```")
    assert f"<code>{written}\n</code>" in views.markdown("    K<sub>t</sub><br>")
    # A closing tag in code closes nothing outside it.
    assert views.markdown("<sub>a `</sub>`") == "<p>&lt;sub&gt;a <code>&lt;/sub&gt;</code></p>\n"


def test_sub_and_sup_in_one_line_versions() -> None:
    reply = "## K<sub>t</sub> is *10*<br>m<sup>2</sup> <b>x</b>\n\nMore."
    assert views.first_line_inline(reply) == (
        "K<sub>t</sub> is <em>10</em>\nm<sup>2</sup> &lt;b&gt;x&lt;/b&gt;"
    )
    assert views.first_line_inline("a <sub>b <script>") == "a &lt;sub&gt;b &lt;script&gt;"
    assert views.first_line_inline("<br>\n\nIt works.") == "It works."
    assert views.first_line_inline("") == ""
    assert views.first_line(reply) == "Kt is 10 m2 <b>x</b>"
    assert views.summary(reply) == "Kt is 10 m2 <b>x</b>: More."
    assert views.reply_line(None, _open_card(Kind.REPLY, reply)) == (
        "Agent said: Kt is 10 m2 <b>x</b>"
    )
    assert views.first_line("`K<sub>t</sub>` and a stray <sub>") == (
        "K<sub>t</sub> and a stray <sub>"
    )
    assert views.first_line("![K<sub>t</sub> over time](kt.png)") == "Kt over time"


def test_a_messages_images_come_from_the_project(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "shot.png").write_bytes(b"\x89PNG")
    project = ProjectRow("alpha", tmp_path, "m", 1, None, RunState.IDLE, None, None, None)
    html = views.markdown("![The shot](docs/shot.png) ![gone](gone.png)", project)
    assert 'src="/projects/alpha/media?path=docs/shot.png" alt="The shot"' in html
    assert 'src="gone.png"' in html
    assert 'src="docs/shot.png"' in views.markdown("![The shot](docs/shot.png)")  # no project


def test_a_markdown_files_links_open_the_files_they_name(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "PLAN.md").write_text("# Plan\n")
    (tmp_path / "docs" / "guide.md").write_text(
        "[The plan](../PLAN.md#step-1), [the web](https://example.com), [nowhere](gone.md)"
    )
    md = views.read_artifact(tmp_path / "docs" / "guide.md", tmp_path, project="alpha")
    assert md.html is not None
    assert 'href="/projects/alpha/file?path=PLAN.md#md-step-1"' in md.html
    assert 'href="https://example.com"' in md.html and 'href="gone.md"' in md.html


def test_turns_and_the_conversation_before_a_card() -> None:
    you = views.Said("user", "fix it")
    call = views.ToolCall("Bash", "make", "make", "ok")
    done = views.Said("assistant", "Fixed it.")
    entries: list[views.Entry] = [
        views.Said("assistant", "hello"),
        views.Said("user", "one"),
        views.Said("assistant", "1"),
        views.Said("user", "two"),
        views.Said("assistant", "2"),
        you,
        call,
        done,
    ]
    assert [t.asked.text if t.asked else None for t in views.turns(entries)] == [
        None,
        "one",
        "two",
        "fix it",
    ]
    # A merged reply card ends with the turn's reply, so the turn drops it.
    talk = views.conversation(views.session_turns(entries, reply="2\n\n---\n\nFixed it."))
    assert talk.earlier == 1
    assert [t.asked.text if t.asked else None for t in talk.shown] == ["one", "two", "fix it"]
    assert talk.shown[-1].steps == [call]
    # A permission card shows no reply, so nothing is dropped.
    assert views.conversation(views.session_turns(entries)).shown[-1].steps == [call, done]
    assert views.conversation([]) == views.Conversation(0, [])
    # An old card's turn, further back than the last few, starts it there.
    talk = views.conversation(views.session_turns(entries), start=0)
    assert (talk.earlier, len(talk.shown)) == (0, 4)


def test_what_a_sessions_page_needs_to_keep_up() -> None:
    """A session's page says what it drew (views.Drawn), and gets back only
    what changed: a call drawn again with its result, steps added, turns
    added; and all its turns again when they are not a start of the
    session's, as after a short read."""
    you = views.Said("user", "go")
    call = views.ToolCall("Bash", "make", "make", None)
    turns = [views.Turn(None, [views.Said("assistant", "hi")]), views.Turn(you, [call])]
    was = views.drawn(turns, 1, "working")
    assert was == views.Drawn(1, 1, 1, 1, 0, "working")
    assert views.update(turns, was, "working") is None

    done, said = replace(call, result="ok"), views.Said("assistant", "Done.")
    turns[1] = views.Turn(you, [done, said])
    u = views.update(turns, was, "idle")
    assert u == views.Update(views.Drawn(1, 1, 2, 0, 2, "idle"), False, [done, said], [])
    assert u is not None

    more = views.Turn(views.Said("user", "more"), [])
    u = views.update([*turns, more], u.now, "idle")
    assert u == views.Update(views.Drawn(1, 2, line="idle"), False, [], [more])
    assert u is not None
    assert views.update(turns[:1], u.now, "idle") == views.Update(
        views.Drawn(1, 0, line="idle"), True, [], []
    )


def test_a_reply_as_one_plain_line() -> None:
    assert views.first_line("\n\n## **Done:** the `reset` flow\n\nMore.") == "Done: the reset flow"
    assert views.first_line("```python\nx = 1\n```") == "x = 1"  # a fence has no words
    assert views.first_line("- one\n- two") == "one"
    assert views.first_line("  \n") == ""
    # The first paragraph, with the headings over it, on one line.
    assert views.summary("# Summary\n\nIt works.\nTests pass.\n\nDetails.") == (
        "Summary: It works. Tests pass."
    )
    assert views.summary("It works.") == "It works."
    assert views.summary("") == ""
    assert views.summary("word " * 100, limit=20) == "word word word word…"
    assert views.clip("a\nb   c", 10) == "a b c"


def test_a_plain_line_shows_a_links_words_not_its_address() -> None:
    """An overview row, or a row's history, shows a link in a reply as the
    card does, by its words, not as Markdown with its address."""
    reply = "The draft is in [posts/wal.md](posts/wal.md): about 230 words.\n\nMore."
    assert views.first_line(reply) == "The draft is in posts/wal.md: about 230 words."
    assert views.reply_line(None, _open_card(Kind.REPLY, reply)) == (
        "Agent said: The draft is in posts/wal.md: about 230 words."
    )
    assert views.summary("See [the notes](docs/notes.md) and <https://example.com>.") == (
        "See the notes and https://example.com."
    )
    # An image by its alt text; emphasis and code marks go.
    assert views.first_line("![A chart](c.png) shows *why*, _not_ ~~how~~ `x`.") == (
        "A chart shows why, not how x."
    )
    # A line of nothing but an image with no alt text has no words.
    assert views.first_line("![](c.png)\n\nIt works.") == "It works."


def _open_card(kind: Kind, body: str) -> CardRow:
    return CardRow(1, "alpha", kind, body, CardState.OPEN, None, 1.0, None, None)


def test_an_overview_row_says_what_the_agent_said_last() -> None:
    reply = _open_card(Kind.REPLY, "**Password reset is in.**\n\nAll tests pass.")
    assert views.reply_line(None, reply) == "Agent said: Password reset is in."
    # What it said while its background work runs on comes first.
    assert views.reply_line("Reviewers are running.\nMore.", reply) == (
        "Agent said: Reviewers are running."
    )
    assert (
        views.reply_line("", reply) == "Agent said: Password reset is in."
    )  # paused, said nothing
    bash = {"tool_name": "Bash", "tool_input": {"command": "npm test\nnpm run lint"}}
    edit = {
        "tool_name": "Edit",
        "tool_input": {"file_path": "a.py", "old_string": "", "new_string": "x"},
    }
    other = {"tool_name": "WebFetch", "tool_input": {"url": "https://example.com"}}
    assert views.reply_line(None, _open_card(Kind.PERMISSION, json.dumps(bash))) == (
        "Asks to use Bash: npm test"
    )
    assert views.reply_line(None, _open_card(Kind.PERMISSION, json.dumps(edit))) == (
        "Asks to use Edit: a.py"
    )
    assert views.reply_line(None, _open_card(Kind.PERMISSION, json.dumps(other))) == (
        "Asks to use WebFetch"
    )
    # At work on your message with nothing said yet.
    assert views.reply_line(None, None) == ""


def test_recent_turns_as_a_short_running_log() -> None:
    def turn(n: int) -> list[views.Entry]:
        return [views.Said("user", f"ask {n}"), views.Said("assistant", f"answer {n}")]

    entries: list[views.Entry] = [views.Said("assistant", "before your first message")]
    for n in range(1, 5):
        entries += turn(n)
    entries += [
        views.Said("user", "Add a password reset flow.\n\nKeep the tests passing."),
        views.ToolCall("Write", "reset.py", "{}", "ok"),
        views.Said("assistant", "Writing it now."),
        views.Said("note", "<task-notification>tests done</task-notification>"),
        views.ToolCall("Bash", "pytest", "pytest", "ok"),
        views.Said("assistant", "## Done\n\nReset is in.\nTests pass.\n\nLook at reset.py."),
        views.Said("user", "Now rate-limit it."),
        views.ToolCall("Read", "login.py", "{}", None),
    ]
    log = views.recent(views.turns(entries))
    assert [(line.who, line.text, line.tools) for line in log] == [
        ("you", "ask 3", 0),  # the last four turns, newest last
        ("agent", "answer 3", 0),
        ("you", "ask 4", 0),
        ("agent", "answer 4", 0),
        ("you", "Add a password reset flow. Keep the tests passing.", 0),
        ("agent", "Done: Reset is in. Tests pass.", 2),  # its last words, not "Writing it now."
        ("you", "Now rate-limit it.", 0),
        ("agent", "", 1),  # at work, nothing said yet
    ]
    assert log[5].full.startswith("## Done Reset is in.")
    assert views.recent(views.turns(entries[:1])) == [
        views.LogLine("agent", "before your first message", "before your first message")
    ]
    assert views.recent([]) == []


def test_a_long_or_unknown_call_still_fits_one_line() -> None:
    contents: list[tuple[str, object]] = [
        ("assistant", [_use("t1", "Bash", command="x " * 200), _use("t2", "Mystery", n=3, q="hi")])
    ]
    bash, mystery = views.entries(contents, Path("/repo"))
    assert isinstance(bash, views.ToolCall)
    assert isinstance(mystery, views.ToolCall)
    assert len(bash.summary) == views.SUMMARY_LIMIT
    assert bash.summary.endswith("…")
    assert mystery.summary == "hi"  # the first text field
