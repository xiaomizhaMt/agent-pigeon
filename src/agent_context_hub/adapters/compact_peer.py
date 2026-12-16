"""Readable peer messages with a bounded, exact-body correlation footer."""

import re
import xml.etree.ElementTree as ET

from agent_context_hub.domain.endpoints import MESSAGE_ENDPOINTS
from agent_context_hub.domain.message_routes import MAX_MESSAGE_BYTES, RouteSession

UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
FOOTER = re.compile(
    rf"\[ACH/3 (?P<kind>task|reply)=(?P<id>{UUID})"
    rf"(?: for=(?P<request>{UUID}))? n=(?P<size>[1-9][0-9]{{0,4}})\]"
)


def memory_citation_span(text: str) -> tuple[int, int] | None:
    """Locate only the trailing citation structure accepted by the native reply observer."""
    opening, closing = "<oai-mem-citation>", "</oai-mem-citation>"
    if text.count(opening) != 1 or text.count(closing) != 1:
        return None
    start = text.index(opening)
    end = text.index(closing) + len(closing)
    if end <= start or not text[:start].strip() or text[end:].strip():
        return None
    footer = text[start:end]
    if len(footer) > 65536 or "<!" in footer or "<?" in footer:
        return None
    try:
        root = ET.fromstring(footer)
    except ET.ParseError:
        return None
    if (
        root.tag != "oai-mem-citation"
        or root.attrib
        or (root.text or "").strip()
        or [child.tag for child in root] != ["citation_entries", "rollout_ids"]
        or any(child.attrib or len(child) or (child.tail or "").strip() for child in root)
    ):
        return None
    return start, end


def display_reply_text(text: str, source_session_id: str) -> str:
    """Project a Codex reply for reading; never mutate the stored original or its hash."""
    span = memory_citation_span(text) if source_session_id.startswith("codex:") else None
    return text[:span[0]] + text[span[1]:] if span is not None else text


def source_label(session: RouteSession) -> str:
    title = " ".join((session.title or "未命名对话").split())[:80]
    scope = {"projectless": "（无项目）", "unknown": "（项目未知）"}.get(session.project_kind, "")
    endpoint = MESSAGE_ENDPOINTS[session.endpoint].display_name
    return f"来自 {endpoint}「{title}」{scope}"


def wrap(payload: str, kind: str, message_id: str, request: str | None = None) -> str:
    # n counts Unicode characters in the exact preceding payload, including its separators.
    # Native clients may add their own prefix/suffix. No start banner or JSON is needed.
    payload += "\n\n"
    reference = f" for={request}" if request is not None else ""
    return f"{payload}[ACH/3 {kind}={message_id}{reference} n={len(payload)}]"


def spans(text: str) -> list[tuple[int, int, dict[str, object]]]:
    result = []
    for match in FOOTER.finditer(text):
        count = int(match["size"])
        start, end = match.start() - count, match.end()
        if (
            start < 0
            or count > MAX_MESSAGE_BYTES
            or not text.startswith("来自 ", start)
            or not text[start:match.start()].endswith("\n\n")
            or len(text[start:end].encode("utf-8")) > MAX_MESSAGE_BYTES
            or (match["kind"] == "reply") != (match["request"] is not None)
        ):
            continue
        data: dict[str, object] = {
            "format": "ach.peer/3",
            "kind": "task" if match["kind"] == "task" else "reply_ready",
        }
        if match["kind"] == "task":
            data["request_id"] = match["id"]
        else:
            data["notification_id"] = match["id"]
            data["request_ids"] = [match["request"]]
        result.append((start, end, data))
    return result


def preview(text: str, max_bytes: int = 768) -> tuple[str, bool]:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text, True
    return raw[:max_bytes].decode("utf-8", errors="ignore"), False
