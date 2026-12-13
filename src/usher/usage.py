"""How the user has used Usher over the last days, summed from what the hub
records already (the events and the cards), for the usher agent's `usage`
tool: to see what goes well and what does not, and to suggest what would help.
"""

from __future__ import annotations

import statistics
import time
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, cast

from usher import views
from usher.cards import CardState, Kind
from usher.db import CardRow, EventRow

REPEATED_LIMIT = 12  # of what the user said more than once
TOP_RULES = 3  # the rules that saved the most questions, named
# Events counted by who did it: the user, or the usher agent ("usher").
BY_WHOM = ("card_snoozed", "focus_set", "focus_cleared", "weight_changed", "turn_stopped")
DEALT_WITH = (CardState.ANSWERED, CardState.CLOSED)


def span(seconds: float) -> str:
    """A length of time, as "40 s", "12 min", "3 h 5 min" or "2 d 4 h"."""
    s = int(seconds)
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min"
    if s < 86400:
        h, m = divmod(s // 60, 60)
        return f"{h} h {m} min" if m else f"{h} h"
    d, h = divmod(s // 3600, 24)
    return f"{d} d {h} h" if h else f"{d} d"


@dataclass
class _Repo:
    cards: list[CardRow] = field(default_factory=lambda: [])
    counts: Counter[str] = field(default_factory=lambda: Counter[str]())


def _waits(cards: Sequence[CardRow]) -> list[float]:
    """How long each card dealt with waited for the user."""
    return [
        c.answered_at - c.created_at
        for c in cards
        if c.state in DEALT_WITH and c.answered_at is not None
    ]


def _plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def _said(text: str) -> str:
    return " ".join(text.lower().split()).rstrip(".!")


def summary(
    events: Sequence[EventRow],
    cards: Sequence[CardRow],
    repos: Mapping[str, str],
    since: float,
    now: float,
) -> str:
    """The events and cards since `since`, summed, overall and per repo (a
    task counts toward its repo: `repos` maps a task's name to its repo's,
    and a task started since is found from its event)."""
    repo_of = dict(repos)
    for e in events:
        if e.type == "task_started" and e.project and e.payload.get("repo"):
            repo_of[e.project] = str(e.payload["repo"])
    per: defaultdict[str, _Repo] = defaultdict(_Repo)
    for c in cards:
        per[repo_of.get(c.project, c.project)].cards.append(c)
    said: Counter[str] = Counter()
    sent_by: Counter[str] = Counter()  # replies a card's button sent, not typed
    overall: Counter[str] = Counter()
    by_rule: Counter[str] = Counter()  # the questions each repo's rule answered
    for e in events:
        repo = repo_of.get(e.project, e.project) if e.project else None
        kind = e.type
        if kind in BY_WHOM:
            kind = f"{kind} by {e.payload.get('by') or 'you'}"
        overall[kind] += 1
        if repo is not None:
            per[repo].counts[kind] += 1
        text = e.payload.get("text") if e.type == "instruction_sent" else e.payload.get("answer")
        if e.type in ("instruction_sent", "card_answered", "card_closed") and text:
            by = e.payload.get("by")
            if by:
                sent_by[str(by)] += 1
            else:
                said[_said(str(text))] += 1
        found = e.payload.get("rules")
        if e.type == "permission_allowed_by_rule" and isinstance(found, list):
            for rule in cast("list[Any]", found):
                by_rule[f"{repo}: {rule}" if repo else str(rule)] += 1

    started = time.strftime("%a %-d %b %H:%M", time.localtime(since))
    lines = [f"Since {started} ({span(now - since)} ago):"]
    by_kind = Counter(c.kind for c in cards)
    by_state = Counter(c.state for c in cards)
    lines.append(
        f"Cards: {len(cards)} raised ({by_kind[Kind.REPLY]} replies, "
        f"{_plural(by_kind[Kind.PERMISSION], 'permission question')}); "
        f"{by_state[CardState.ANSWERED]} answered, {by_state[CardState.CLOSED]} closed, "
        f"{by_state[CardState.STALE]} gone stale, {by_state[CardState.OPEN]} still open."
    )
    saved = overall["permission_allowed_by_rule"]
    line = (
        f"Permission questions a repo's rule allowed with no card: {saved}"
        f" (rules kept: {overall['rule_added']} added, {overall['rule_removed']} removed)"
    )
    if by_rule:
        top = ", ".join(f"{rule} {n}" for rule, n in by_rule.most_common(TOP_RULES))
        line += f"; the most by {top}"
    lines.append(line + ".")
    waits = _waits(cards)
    if waits:
        longest = max(
            (c for c in cards if c.state in DEALT_WITH and c.answered_at is not None),
            key=lambda c: (c.answered_at or 0) - c.created_at,
        )
        lines.append(
            f"Before you dealt with a card: median {span(statistics.median(waits))}, "
            f"longest {span(max(waits))} (card {longest.id}, {longest.project})."
        )

    def by_whom(kind: str) -> str:
        return (
            f"{overall[f'{kind} by you']} by you, {overall[f'{kind} by usher']} by the usher agent"
        )

    brought_back = overall["card_unsnoozed"] + overall["card_unskipped"]
    lines.append(
        f'Skipped: {overall["card_skipped"]}. Set aside with "not now": '
        f"{by_whom('card_snoozed')}. Brought back: {brought_back}."
    )
    lines.append(
        f"Instructions sent: {overall['instruction_sent']}. Tasks: "
        f"{overall['task_started']} started, {overall['task_finished']} finished, "
        f"{overall['task_discarded']} discarded, {overall['task_kept']} kept when finishing "
        "failed."
    )
    lines.append(
        f"Focus set: {by_whom('focus_set')}. Weights changed: {by_whom('weight_changed')}."
    )
    offered = sum(1 for c in cards if c.replies)
    if offered or sent_by:
        lines.append(
            f"Replies sent by a card's buttons or keys, not typed: "
            f'{sent_by["button"]} "merge and close", {sent_by["suggestion"]} of the replies '
            f"a card offered (offered on {_plural(offered, 'card')})."
        )
    # A session stopped mid-work (Stop, Esc, or the usher agent asked): its
    # work was going the wrong way. A turn a restart cut off is not one.
    if overall["turn_stopped by you"] or overall["turn_stopped by usher"]:
        lines.append(f"Sessions stopped mid-work: {by_whom('turn_stopped')}.")
    trouble = {
        "session_ended": ("session", "stopped"),
        "turn_interrupted": ("turn", "cut off by a restart"),
        "message_lost": ("message", "lost"),
    }
    went_wrong = [
        f"{_plural(overall[k], noun)} {what}" for k, (noun, what) in trouble.items() if overall[k]
    ]
    if went_wrong:
        lines.append("Went wrong: " + ", ".join(went_wrong) + ".")
    if per:
        lines.append("")
        lines.append("Per repo, its tasks included:")
    for name, r in sorted(per.items(), key=lambda kv: -len(kv[1].cards)):
        parts = [_plural(len(r.cards), "card")]
        repo_waits = _waits(r.cards)
        if repo_waits:
            parts[0] += f" (median wait {span(statistics.median(repo_waits))})"
        for kind, noun, what in (
            ("card_skipped", "skip", ""),
            ("card_snoozed by you", "card", " set aside by you"),
            ("turn_stopped by you", "session", " stopped by you"),
            ("instruction_sent", "instruction", " sent"),
            ("task_started", "task", " started"),
            ("permission_allowed_by_rule", "permission question", " allowed by a rule"),
        ):
            if r.counts[kind]:
                parts.append(_plural(r.counts[kind], noun) + what)
        lines.append(f"- {name}: {', '.join(parts)}.")
    repeated = [(text, n) for text, n in said.most_common(REPEATED_LIMIT) if n > 1]
    if repeated:
        lines.append("")
        lines.append("What you said more than once, in replies to cards and instructions:")
        lines += [f'- {n} times: "{views.clip(text, 100)}"' for text, n in repeated]
    return "\n".join(lines)
