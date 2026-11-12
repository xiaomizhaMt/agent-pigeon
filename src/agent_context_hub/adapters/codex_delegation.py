"""Native peer-message bubble wrapper. The self-link is presentation, never sender identity."""

import re

from agent_context_hub.domain.message_routes import MAX_MESSAGE_BYTES, RouteError
from agent_context_hub.domain.messaging import native_uuid

from .compact_peer import spans

MARKED_WRAPPER = re.compile(
    r"<codex_delegation>\n  <source_thread_id>([^<\n]+)</source_thread_id>\n"
    r"  <ach_bridge>3</ach_bridge>\n  <input>([\s\S]*)</input>\n</codex_delegation>"
)
NATIVE_WRAPPER = re.compile(
    r"<codex_delegation>\n  <source_thread_id>([^<\n]+)</source_thread_id>\n"
    r"  <input>([\s\S]*)</input>\n</codex_delegation>"
)


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _wrapper(target_id: str, body: str, *, marked: bool) -> str:
    if not native_uuid(target_id):
        raise RouteError("invalid_input")
    return (
        "<codex_delegation>\n"
        f"  <source_thread_id>{target_id}</source_thread_id>\n"
        + ("  <ach_bridge>3</ach_bridge>\n" if marked else "")
        + f"  <input>{_escape(body)}</input>\n"
        "</codex_delegation>"
    )


def bubble(target_id: str, body: str) -> str:
    """New tasks use the native field set; old marked wrappers are read-only."""
    return _wrapper(target_id, body, marked=False)


def claims_wrapper(text: object) -> bool:
    # Native trim also accepts leading BOM/space. Reject rather than parse an inner ACH span.
    return isinstance(text, str) and re.match(r"[\s\ufeff]*<codex_delegation", text) is not None


def _complete_task(body: str) -> bool:
    candidates = spans(body)
    outer = [
        c for c in candidates if all(c[0] <= other[0] and c[1] >= other[1] for other in candidates)
    ]
    return bool(
        len(outer) == 1 and outer[0][:2] == (0, len(body)) and outer[0][2].get("kind") == "task"
    )


def unbubble(text: object) -> tuple[str, str] | None:
    """Read canonical old/new peer wrappers; the ledger checks the whole original hash."""
    if (
        not isinstance(text, str)
        or not text.startswith("<codex_delegation>")
        or len(text.encode("utf-8")) > MAX_MESSAGE_BYTES
        or "<!" in text
        or "<?" in text
    ):
        return None
    marked = MARKED_WRAPPER.fullmatch(text)
    match = marked or NATIVE_WRAPPER.fullmatch(text)
    if match is None:
        return None
    target, encoded = match.groups()
    if not native_uuid(target):
        return None
    # Match the native parser's three replacements exactly, without XML newline folding.
    body = encoded.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    if _wrapper(target, body, marked=marked is not None) != text:
        return None
    if marked is None and not _complete_task(body):
        return None
    return target, body
