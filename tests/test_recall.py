"""Recall: the usher agent's search of its past chats and transcripts."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from usher import recall
from usher.db import ChatRow

DAY = 1_766_000_000.0  # some time in December 2025, as good as any

# What the user said on 2026-12-16, as the database kept it, in their words:
# "junior" is not among them.
ASKED = (
    "Here's a card for cstech, but it is a general issue. I'm trying to get one of my "
    "engineers to get better at coding for data analysis. It's python, and working in "
    "python notebooks."
)


def row(
    row_id: int, role: str, text: str, at: float = DAY, chat: int = 1, **payload: Any
) -> ChatRow:
    return ChatRow(row_id, chat, at, role, text, payload)


def entry(kind: str, content: Any, at: str = "2025-12-17T17:10:00.000Z", **more: Any) -> str:
    message = {"role": kind, "content": content}
    return json.dumps({"type": kind, "timestamp": at, "message": message, **more})


TRANSCRIPT = [
    entry("user", "<usher_state>…</usher_state>\n\nreview https://example.com/post"),
    entry(
        "assistant",
        [
            {
                "type": "tool_use",
                "id": "t1",
                "name": "WebFetch",
                "input": {"url": "https://example.com/post"},
            },
            {"type": "tool_use", "id": "t2", "name": "mcp__usher__state", "input": {}},
            {
                "type": "tool_use",
                "id": "t3",
                "name": "mcp__usher__set_weight",
                "input": {"project": "a"},
            },
        ],
    ),
    entry(
        "user",
        [
            {
                "type": "tool_result",
                "tool_use_id": "t1",
                "content": "The post argues for pure functions. " * 10,
            },
            {"type": "tool_result", "tool_use_id": "t2", "content": "The queue is empty. " * 20},
            {
                "type": "tool_result",
                "tool_use_id": "t3",
                "content": [{"type": "text", "text": "Done."}],
            },
        ],
    ),
    entry("assistant", [{"type": "text", "text": "The post says to write pure functions."}]),
    # A subagent's, and a line the CLI is still writing: neither counts.
    entry(
        "user",
        [{"type": "tool_result", "tool_use_id": "t1", "content": "sidechain " * 40}],
        isSidechain=True,
    ),
    entry(
        "user",
        "This session is being continued from a previous conversation. Summary: the user "
        "wants tuples and indices for the analysis notebook.",
        at="2025-12-18T09:00:00.000Z",
        isCompactSummary=True,
    ),
    '{"type": "user", "timest',
]


def test_the_chat_and_the_transcripts_as_passages() -> None:
    rows = [
        row(1, "you", ASKED),
        row(2, "usher", "Here are the rules, short enough to pin up."),
        row(3, "tool", "Started cstech-notebook-rules."),
        row(4, "proposal", "Go on.", kind="send", project="alpha", status="dismissed"),
        row(5, "waiting", "not yet"),
    ]
    passages = recall.from_chat(rows)
    assert [(p.who, p.row) for p in passages] == [
        ("the user", 1),
        ("you (the usher agent)", 2),
        ("you did", 3),
        ("you proposed", 4),
    ]
    assert passages[3].text == "(send alpha, dismissed) Go on."
    read = recall.from_transcript(TRANSCRIPT)
    assert [p.who for p in read] == ["read a page", "a summary of the conversation before it"]
    assert read[0].text.startswith("https://example.com/post\nThe post argues for pure functions.")
    assert read[0].row is None and read[1].text.endswith("for the analysis notebook.")


def test_the_transcripts_are_read_again_only_when_one_changed(tmp_path: Path) -> None:
    folder = recall.folder_for(Path("/Users/me/.cache/usher/usher-agent"), tmp_path)
    assert folder == tmp_path / "-Users-me--cache-usher-usher-agent"
    found = recall.Transcripts(folder)
    assert found.passages() == []  # no folder yet
    folder.mkdir()
    path = folder / "s1.jsonl"
    path.write_text("\n".join(TRANSCRIPT[:4]) + "\n")
    first = found.passages()
    assert len(first) == 1
    assert found.passages()[0] is first[0]  # kept, not read again
    path.write_text("\n".join(TRANSCRIPT) + "\n")
    os.utime(path, (DAY, DAY))
    assert len(found.passages()) == 2


def test_a_search_finds_the_chat_by_the_words_the_user_would_use() -> None:
    """The case of 2026-12-18: asked about "guidance for a junior engineer
    about coding approaches for data analysis", the chat said "one of my
    engineers … coding for data analysis"."""
    passages = recall.from_chat(
        [
            row(1, "you", ASKED),
            row(2, "usher", "Data first: here is the queue.", at=DAY + 99),
            row(3, "you", "start a task to fix the CSV export", at=DAY + 200),
            row(4, "usher", "Started it; the data is in the analysis tab.", at=DAY + 300),
        ]
    )
    query = "guidance for a junior engineer about coding approaches for data analysis"
    assert recall.words(query) == [
        "guidance",
        "junior",
        "engineer",
        "coding",
        "approaches",
        "data",
        "analysis",
    ]
    hits = recall.search(passages, query)
    assert [h.passage.row for h in hits] == [1, 4, 2]  # the most words first, then the latest
    assert hits[0].snippet.startswith("Here's a card for cstech")
    assert recall.search(passages, "the of and") == []
    assert recall.search(passages, "kubernetes") == []
    text = recall.render(hits, query)
    assert text.startswith(f'Found 3 for "{query}", the best first:')
    assert "chat row 1, the user: Here's a card" in text
    assert "Read a day's chat whole with read_chat (day: " in text
    assert recall.render([], "kubernetes").startswith(
        'Nothing in the past chats matches "kubernetes"'
    )


def test_a_snippet_is_cut_around_what_matched() -> None:
    text = "a" * 1000 + " needle " + "b" * 1000
    cut = recall.snippet(text, 1001, 100)
    assert cut.startswith("…") and cut.endswith("…") and "needle" in cut
    assert recall.snippet("short text", 0) == "short text"


def test_a_past_days_chat_line_by_line() -> None:
    assert recall.chat_line(row(1, "you", "hi", images=[7])) is not None
    lines = [
        recall.chat_line(row(1, "you", "hi", images=[7])),
        recall.chat_line(row(2, "usher", "Hello.")),
        recall.chat_line(row(3, "tool", "Weight of a set to 3.")),
        recall.chat_line(
            row(
                4, "proposal", "Go.", kind="task", project="a", status="done", result="Started a-1."
            )
        ),
        recall.chat_line(row(5, "timer", "Stretch.", timer=2)),
        recall.chat_line(row(6, "note", "Usher restarted.")),
        recall.chat_line(row(7, "waiting", "later")),
    ]
    said = [line.split(" ", 1)[1] if line else None for line in lines]
    assert said == [
        "The user: hi [images 7]",
        "You: Hello.",
        "→ Weight of a set to 3.",
        "You proposed (task a, done): Go. → Started a-1.",
        "Timer 2 fired: Stretch.",
        "Usher: Usher restarted.",
        None,
    ]


def test_a_page_with_unicode_line_breaks_in_it_is_found(tmp_path: Path) -> None:
    """JSON leaves U+2028 and U+0085 as they are, and the CLI writes them so."""
    text = "Pure functions.\u2028Tuples and indices.\u0085" + "The rest of the page. " * 20
    call = {"type": "tool_use", "id": "t1", "name": "WebFetch", "input": {"url": "https://a.b/c"}}
    result = {"type": "tool_result", "tool_use_id": "t1", "content": text}
    entries = [json.loads(entry("assistant", [call])), json.loads(entry("user", [result]))]
    written = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries)
    (tmp_path / "s.jsonl").write_text(written, encoding="utf-8")
    [passage] = recall.Transcripts(tmp_path).passages()
    assert "Tuples and indices." in passage.text
