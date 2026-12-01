from __future__ import annotations

import json
from pathlib import Path

import pytest

from usher import views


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


def test_takeover_command() -> None:
    assert views.takeover_command(Path("/a b"), "s-1") == "cd '/a b' && claude --resume s-1"
    assert views.takeover_command(Path("/a"), None) is None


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


def test_transcript_entries() -> None:
    entries = views._entries(  # pyright: ignore[reportPrivateUsage]
        "assistant",
        [
            {"type": "thinking", "thinking": "hmm"},
            {"type": "text", "text": "Running it."},
            {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}},
        ],
    )
    assert [(e.kind, e.name) for e in entries] == [("text", ""), ("tool_use", "Bash")]
    results = views._entries(  # pyright: ignore[reportPrivateUsage]
        "user", [{"type": "tool_result", "content": [{"type": "text", "text": "x" * 5000}]}]
    )
    assert results[0].kind == "tool_result"
    assert results[0].text.endswith("(1000 more characters)")
    assert views._entries("user", "hello")[0].text == "hello"  # pyright: ignore[reportPrivateUsage]
