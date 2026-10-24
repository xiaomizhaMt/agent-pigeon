"""B's native bubble wrapper. The self-link is presentation, never sender identity."""

import re

from agent_context_hub.domain.message_routes import MAX_MESSAGE_BYTES, RouteError
from agent_context_hub.domain.messaging import native_uuid

DISPLAY_NOTICE = "上方链接仅返回本对话；正常回复由 B 自动回传。"
WRAPPER = re.compile(
    r"<codex_delegation>\n  <source_thread_id>([^<\n]+)</source_thread_id>\n"
    r"  <ach_bridge>3</ach_bridge>\n  <input>([\s\S]*)</input>\n</codex_delegation>"
)


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def bubble(target_id: str, body: str) -> str:
    if not native_uuid(target_id):
        raise RouteError("invalid_input")
    return (
        "<codex_delegation>\n"
        f"  <source_thread_id>{target_id}</source_thread_id>\n"
        "  <ach_bridge>3</ach_bridge>\n"
        f"  <input>{_escape(body)}</input>\n"
        "</codex_delegation>"
    )


def unbubble(text: object) -> tuple[str, str] | None:
    """Accept only our canonical marked wrapper; ledger checks the whole original hash."""
    if (
        not isinstance(text, str)
        or not text.startswith("<codex_delegation>")
        or len(text.encode("utf-8")) > MAX_MESSAGE_BYTES
        or "<!" in text
        or "<?" in text
    ):
        return None
    match = WRAPPER.fullmatch(text)
    if match is None:
        return None
    target, encoded = match.groups()
    if not native_uuid(target):
        return None
    # Match the native parser's three replacements exactly, without XML newline folding.
    body = encoded.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    return (target, body) if bubble(target, body) == text else None
