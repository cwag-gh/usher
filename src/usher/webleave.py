"""The usher agent's leave to use the web, read from what the user writes.

By the user's rule of 2026-12-23, the agent searches or fetches only with
their leave for the day: a message that asks for the web ("If I say to
'search the web' as part of the task description, that should be read as
permission"), or a yes to its question whether it may (`ask_web`). These are
the two readings of the user's words, kept apart from the agent's state
(usher_agent.py), and kept strict: a message read wrongly as asking lets the
agent use the web for the rest of the day and stops holding that turn's
actions for a click, so a negation ("don't use the web", "no need to search
online", "please don't") is never leave, and a link to this machine or its
network asks for no web page.
"""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit

# A message that asks for the web: it links a page, says to search or look
# something up on the web (or online), or to google it, or to use the web.
ASKS = re.compile(
    # To google, the verb, not the company's name ("the Google sign-in").
    r"\bgoogling\b"
    r"|(?:^|[.!?,;:\n]\s*|\b(?:please|just|to|and|then|you|also)\s+)google\s+"
    r"(?:it|that|this|them|these|those|the|what|how|why|who|where|when|whether)\b"
    r"|\bsearch(ing)? google\b"
    r"|\b(search|look|check|find)\w*\b[^.?!\n]{0,60}\bon google\b"
    r"|\bweb ?search"
    r"|\bon the (web|internet)\b"
    r"|\b(search|look|check|find|research|browse|dig)\w*\b[^.?!\n]{0,60}\b(web|internet)\b"
    r"|\b(search|look)\w*\b[^.?!\n]{0,60}\bonline\b"
    r"|\b(use|using|access)\b[^.?!\n]{0,20}\b(web|internet)\b",
    re.IGNORECASE,
)
LINK = re.compile(r"https?://[^\s<>()\"']+", re.IGNORECASE)
# Words that turn a request for the web into one against it, before it in
# the same sentence: "don't use the web", "answer without searching online".
NOT = re.compile(
    r"\b(don'?t|do not|doesn'?t|never|no need|not|without|avoid|instead of|rather than|skip)\b"
    r"[^.?!\n]{0,40}$",
    re.IGNORECASE,
)
# "the web ui task", "the web-based form", "on Google Drive": the word as part
# of a name, not the web itself.
NAMED = re.compile(
    r"^[\s-]*(based|ui|app|page|server|view|client|frontend|hook|socket"
    r"|drive|docs?|sheet|calendar|cloud|maps|play|analytics|sign|login|auth|oauth)s?\b",
    re.IGNORECASE,
)
# A short reply that says yes, to the agent's question about the web.
YES = re.compile(
    r"\s*(y|yes|yeah|yep|yup|sure|ok|okay|go ahead|go for it|please( do)?|do it|"
    r"allow(ed)?|fine|sounds good|of course|absolutely|certainly)\b",
    re.IGNORECASE,
)
# What makes a short reply no yes, wherever it is in it: "please don't",
# "ok no, skip it", "do it later".
NO = re.compile(
    r"\b(no|not|nope|don'?t|do not|never|later|wait|skip|stop|cancel|instead|hold)\b"
    r"|n't\b",
    re.IGNORECASE,
)
YES_LIMIT = 60  # characters: a longer reply is read as its own message, not as a yes
# Names that are this machine's or its network's, not the internet's.
LOCAL_NAMES = (".localhost", ".local", ".lan", ".internal", ".home.arpa", ".ts.net")


def asks_for_web(text: str) -> bool:
    """Whether the user's message asks the agent to use the web: it links a
    page on the internet, or says to search or look something up on the web
    or online, or to google it, or to use the web; and no negation before it
    in its sentence turns that round."""
    if any(_public(m.group(0)) for m in LINK.finditer(text)):
        return True
    for m in ASKS.finditer(text):
        before = text[: m.start()]
        if NOT.search(before) or NOT.search(m.group(0)):
            continue
        if NAMED.match(text[m.end() :]):
            continue
        return True
    return False


def says_yes(text: str) -> bool:
    """Whether a short reply says yes, as to the agent's question whether it
    may use the web, with nothing in it that says no."""
    return (
        len(text.strip()) <= YES_LIMIT and YES.match(text) is not None and NO.search(text) is None
    )


def _public(url: str) -> bool:
    """Whether a link is to a page on the internet, not on this machine or
    its network, by how it is written (the fetch check, permits, looks the
    host up as well, and refuses those anyway)."""
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        pass
    return "." in host and not host.endswith(LOCAL_NAMES)
