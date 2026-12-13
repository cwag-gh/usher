"""The permission rules Usher keeps for a repo: reading them, what they
allow, and what "Always allow in this repo" starts from."""

from __future__ import annotations

from pathlib import Path

import pytest

from usher import rules
from usher.rules import Rule, RuleError

CWD = Path("/work/webapp")
TASK = Path("/work/webapp_worktrees/fix-login")


def allows(written: list[str], tool: str, cwd: Path = CWD, **tool_input: object) -> list[str]:
    found = rules.allowed_by([rules.parse(r) for r in written], tool, tool_input, cwd)
    return [str(r) for r in found]


@pytest.mark.parametrize(
    ("text", "rule"),
    [
        ("Bash(pytest:*)", Rule("Bash", "pytest:*")),
        ("  Bash( uv run pytest:* ) ", Rule("Bash", "uv run pytest:*")),
        ("Bash(echo (hi))", Rule("Bash", "echo (hi)")),
        ("WebSearch", Rule("WebSearch")),
        ("Edit(src/**)", Rule("Edit", "src/**")),
        ("WebFetch(domain:docs.python.org)", Rule("WebFetch", "domain:docs.python.org")),
        ("mcp__github__get_issue", Rule("mcp__github__get_issue")),
        ("mcp__github__*", Rule("mcp__github__*")),
    ],
)
def test_rules_read_as_claude_code_writes_them(text: str, rule: Rule) -> None:
    assert rules.parse(text) == rule
    assert rules.parse(str(rule)) == rule  # kept as written, read back the same


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("", "is not a rule"),
        ("Bash(pytest", "is not a rule"),
        ("rm -rf /", "is not a rule"),
        ("Ba$h(ls)", "is not a tool's name"),
        ("Bash()", "write Bash alone"),
        ("Bash(:*)", "write Bash alone"),
        ("WebFetch(example.com)", "WebFetch(domain:example.com)"),
        ("Agent(reviewer)", "Write Agent alone"),
    ],
)
def test_a_rule_that_does_not_read_says_why(text: str, said: str) -> None:
    with pytest.raises(RuleError, match=said.replace("(", r"\(").replace(")", r"\)")):
        rules.parse(text)


def test_lines_are_one_rule_each() -> None:
    assert rules.parse_lines("Bash(git status)\n\n  Edit(src/**)\nBash(git status)\n") == [
        Rule("Bash", "git status"),
        Rule("Edit", "src/**"),
    ]
    assert rules.read(["Bash(ls)", "not a rule ("]) == [Rule("Bash", "ls")]


@pytest.mark.parametrize(
    ("rule", "command", "allowed"),
    [
        ("Bash(pytest:*)", "pytest", True),
        ("Bash(pytest:*)", "pytest -x tests/test_hub.py", True),
        ("Bash(pytest *)", "pytest -x", True),
        ("Bash(pytest:*)", "pytestx", False),
        ("Bash(pytest:*)", "uv run pytest", False),
        ("Bash(uv run pytest:*)", "uv  run   pytest -q", True),  # spaces count as one
        ("Bash(git status)", "git status", True),
        ("Bash(git status)", "git status --short", False),
        ("Bash(git * main)", "git merge --no-ff main", True),
        ("Bash(git * main)", "git merge main --no-ff", False),
        ("Bash(npm run test:*)", "npm run test -- --watch", True),
        ("Bash", "rm -rf / $(whoami)", True),  # the whole tool: anything
    ],
)
def test_a_command_rule(rule: str, command: str, allowed: bool) -> None:
    assert bool(allows([rule], "Bash", command=command)) is allowed


@pytest.mark.parametrize(
    ("command", "allowed"),
    [
        ("pytest -q && git status", True),
        ("pytest -q; git status", True),
        ("pytest -q || git status", True),
        ("pytest -q && rm -rf build", False),  # each part needs its rule
        ("pytest -q 2>&1 | tail -20", True),  # a filter reading a pipe needs none
        ("pytest -q | grep FAIL | wc -l", True),
        ("pytest -q | sh", False),
        ("tail -20 log.txt", False),  # but not on its own
        ("pytest -q > /dev/null 2>&1", True),
        ("pytest -q > out.txt", False),  # writes a file
        ("pytest -q >> out.txt", False),
        ("pytest < input.txt", False),
        ("pytest $(cat args)", False),  # runs a command of its own
        ('pytest "$(cat args)"', False),
        ("pytest `cat args`", False),
        ("pytest -k 'a and $(not b)'", True),  # single quotes: just text
        ("pytest -k 'x; rm -rf ~'", True),  # a quoted ; is no break
        ("(pytest)", False),
        ("cd tests && pytest", True),  # into the session's folder
        ("cd /work/webapp/sub && pytest", True),
        ("cd /etc && pytest", False),
        ("cd .. && pytest", False),
        ("cd tests && git status", True),
        ("cd tests", False),  # nothing here a rule allowed
        ("pytest 'unclosed", False),
    ],
)
def test_a_chained_command_needs_a_rule_for_each_part(command: str, allowed: bool) -> None:
    assert bool(allows(["Bash(pytest:*)", "Bash(git status)"], "Bash", command=command)) is allowed


def test_the_rules_a_chained_command_used_are_named() -> None:
    assert allows(
        ["Bash(pytest:*)", "Bash(git status)"], "Bash", command="git status && pytest && pytest"
    ) == ["Bash(git status)", "Bash(pytest:*)"]


def test_splitting_reads_quotes_and_pipes() -> None:
    assert rules.split_command("a 'b; c' | d && e") == [
        ("a 'b; c'", False),
        ("d", True),
        ("e", False),
    ]
    assert rules.split_command('echo "a | b" |& tee x') == [
        ('echo "a | b"', False),
        ("tee x", True),
    ]
    assert rules.split_command(r"find . -name x -exec rm {} \;") == [
        (r"find . -name x -exec rm {} \;", False)
    ]
    assert rules.split_command("sleep 5 &") == [("sleep 5", False)]
    assert rules.split_command("cat <<EOF") is None


@pytest.mark.parametrize(
    ("rule", "tool", "path", "allowed"),
    [
        ("Edit(src/**)", "Edit", "src/usher/hub.py", True),
        ("Edit(src/**)", "Edit", "/work/webapp/src/usher/hub.py", True),
        ("Edit(src/**)", "Write", "src/new.py", True),  # Edit covers what changes a file
        ("Edit(src/**)", "MultiEdit", "src/a.py", True),
        ("Edit(src/**)", "Edit", "tests/test_hub.py", False),
        ("Edit(src/**)", "Edit", "src/../../etc/passwd", False),
        ("Edit(src)", "Edit", "src/a/b.py", True),  # a folder: everything in it
        ("Edit(src/*.py)", "Edit", "src/a.py", True),
        ("Edit(src/*.py)", "Edit", "src/a/b.py", False),
        ("Edit(**/*.md)", "Write", "docs/notes/a.md", True),
        ("Edit(/docs/**)", "Edit", "docs/a.md", True),  # from the session's folder
        ("Edit(//tmp/scratch/**)", "Write", "/tmp/scratch/x.txt", True),
        ("Edit(//tmp/scratch/**)", "Write", "/tmp/other/x.txt", False),
        ("Read(docs/**)", "Grep", "docs", True),  # Read covers what reads files
        ("Read(docs/**)", "Glob", "docs/sub", True),
        ("Read(docs/*.md)", "Grep", "docs", False),  # not all of what is in it
        ("Read(docs/**)", "Grep", "/work/webapp", False),
        ("Read(docs/**)", "Edit", "docs/a.md", False),
        ("Write(src/**)", "Edit", "src/a.py", False),
    ],
)
def test_a_path_rule(rule: str, tool: str, path: str, allowed: bool) -> None:
    field = rules.PATH_FIELDS[tool]
    found = rules.allowed_by([rules.parse(rule)], tool, {field: path}, CWD)
    assert bool(found) is allowed


def test_a_path_rule_is_from_each_sessions_own_folder() -> None:
    """So one rule covers the repo's folder and every task's worktree."""
    assert allows(["Edit(src/**)"], "Edit", TASK, file_path=f"{TASK}/src/a.py")
    assert not allows(["Edit(src/**)"], "Edit", TASK, file_path=f"{CWD}/src/a.py")


def test_a_path_rule_from_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    assert allows(["Edit(~/notes/**)"], "Write", file_path=str(tmp_path / "notes" / "a.md"))


@pytest.mark.parametrize(
    ("rule", "url", "allowed"),
    [
        ("WebFetch(domain:docs.python.org)", "https://docs.python.org/3/library/re.html", True),
        ("WebFetch(domain:python.org)", "https://docs.python.org/3/", False),
        ("WebFetch(domain:*.python.org)", "https://docs.python.org/3/", True),
        ("WebFetch(domain:docs.python.org)", "not a url", False),
        ("WebFetch", "http://127.0.0.1:8765/", True),
    ],
)
def test_a_fetch_rule(rule: str, url: str, allowed: bool) -> None:
    assert bool(allows([rule], "WebFetch", url=url)) is allowed


def test_a_tool_by_its_name() -> None:
    assert allows(["mcp__github__get_issue"], "mcp__github__get_issue", number=1)
    assert not allows(["mcp__github__get_issue"], "mcp__github__merge_pr", number=1)
    assert allows(["mcp__github__*"], "mcp__github__merge_pr")
    assert allows(["mcp__github"], "mcp__github__merge_pr")
    assert not allows(["mcp__github"], "mcp__githubber__x")
    assert allows(["Edit"], "Write", file_path="/etc/hosts")
    assert not allows(["WebSearch"], "Bash", command="ls")


@pytest.mark.parametrize(
    ("command", "suggested"),
    [
        ("pytest -x tests", ["Bash(pytest:*)"]),
        ("git commit -m 'Fix it'", ["Bash(git commit:*)"]),
        ("git --no-pager log", ["Bash(git:*)"]),
        ("uv run pytest -q", ["Bash(uv run pytest:*)"]),
        ("npm run build", ["Bash(npm run build:*)"]),
        ("python -m pytest -q", ["Bash(python -m pytest:*)"]),
        ("python3 /tmp/x.py", ["Bash(python3 /tmp/x.py)"]),  # runs anything: the command
        ("uv run python x.py", ["Bash(uv run python x.py)"]),
        ("FOO=1 make", ["Bash(FOO=1 make)"]),
        ("./scripts/check.sh", ["Bash(./scripts/check.sh)"]),
        ("cd sub && make test 2>&1 | tail -5", ["Bash(make test:*)"]),
        ("git add -A && git commit -m x", ["Bash(git add:*)", "Bash(git commit:*)"]),
        ("ls $(pwd)", ["Bash(ls $(pwd))"]),  # no rule with brackets covers it
    ],
)
def test_usher_suggests_a_command_rule(command: str, suggested: list[str]) -> None:
    found = rules.suggest("Bash", {"command": command}, [], CWD)
    assert [str(r) for r in found] == suggested


def test_the_sessions_own_suggestion_comes_first_if_it_covers_the_request() -> None:
    ask = {"command": "npm test -- --watch"}
    assert rules.suggest("Bash", ask, ["Bash(npm test:*)"], CWD) == [Rule("Bash", "npm test:*")]
    # One that would not allow it, or does not read, gives way to Usher's.
    assert rules.suggest("Bash", ask, ["Bash(npm test)"], CWD) == [Rule("Bash", "npm test:*")]
    assert rules.suggest("Bash", ask, ["Skill(x)"], CWD) == [Rule("Bash", "npm test:*")]


@pytest.mark.parametrize(
    ("tool", "tool_input", "suggested"),
    [
        ("Edit", {"file_path": "/work/webapp/src/app/views.py"}, "Edit(src/app/**)"),
        ("Write", {"file_path": "/work/webapp/README.md"}, "Edit(README.md)"),
        ("Edit", {"file_path": "/etc/hosts"}, "Edit(//etc/**)"),
        ("Grep", {"path": "/work/webapp/docs", "pattern": "x"}, "Read(docs/**)"),
        ("WebFetch", {"url": "https://pypi.org/pypi/nh3/json"}, "WebFetch(domain:pypi.org)"),
        ("WebSearch", {"query": "sqlite wal"}, "WebSearch"),
    ],
)
def test_usher_suggests_other_rules(tool: str, tool_input: dict[str, str], suggested: str) -> None:
    [found] = rules.suggest(tool, tool_input, [], CWD)
    assert str(found) == suggested
    assert rules.allowed_by([found], tool, tool_input, CWD)  # and it covers the request


def test_what_a_rule_looks_at() -> None:
    assert rules.subject("Bash", {"command": "pytest\n  -x", "description": "Tests"}) == "pytest -x"
    assert rules.subject("Write", {"file_path": "a.py", "content": "..."}) == "a.py"
    assert rules.subject("WebFetch", {"url": "https://x.org", "prompt": "?"}) == "https://x.org"
    assert rules.subject("WebSearch", {"query": "x"}) == ""
