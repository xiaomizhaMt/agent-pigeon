"""Versioned, bounded peer data and immutable reply pagination."""

import base64
import hashlib
import json

from agent_context_hub.domain.message_routes import (
    MAX_MESSAGE_BYTES,
    MAX_PAGE_BYTES,
    CallerOrigin,
    ChainOrigin,
    ReplyGroup,
    RouteEnvelope,
    RouteError,
    RouteInput,
    RouteSession,
    RouteTask,
)

from .codex_delegation import bubble, claims_wrapper, unbubble
from .codex_host_protocol import check_submission_size
from .compact_peer import display_reply_text, source_label, spans, wrap

PREFIX = "[agent-context-hub peer/2]\n"
SUFFIX = "\n[/agent-context-hub peer/2]"


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def canonical(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def extract_peer(text: object) -> tuple[dict[str, object], str] | None:
    if not isinstance(text, str):
        return None
    bridge = unbubble(text)
    if bridge is not None:
        # Decode once for the ACH count, but authenticate the entire escaped wire body.
        parsed = extract_peer(bridge[1]) if not bridge[1].startswith("<codex_delegation>") else None
        if parsed is None or parsed[1] != bridge[1] or parsed[0].get("format") != "ach.peer/3":
            return None
        return parsed[0], text
    if claims_wrapper(text):
        return None
    candidates = spans(text)
    if text.count(PREFIX) == 1 and text.count(SUFFIX) == 1:
        begin = text.index(PREFIX)
        start, end = begin + len(PREFIX), text.index(SUFFIX)
        if start <= end <= start + MAX_MESSAGE_BYTES:
            try:
                value = json.loads(text[start:end])
                if isinstance(value, dict) and value.get("format") == "ach.peer/2":
                    candidates.append((begin, end + len(SUFFIX), value))
            except ValueError, TypeError, RecursionError:
                pass
    # A message may quote an older envelope. Only its unique outer envelope counts.
    # Two separate candidate messages are ambiguous and cannot authorize a new chain.
    outer = [
        c for c in candidates if all(c[0] <= other[0] and c[1] >= other[1] for other in candidates)
    ]
    if len(outer) != 1:
        return None
    begin, end, value = outer[0]
    # A prefixed malformed wrapper must not reduce the authenticated range to its input.
    # A complete plain ACH message may still quote a wrapper inside its own body.
    if "<codex_delegation" in text[:begin]:
        return None
    return value, text[begin:end]


def decode_peer(text: object) -> dict[str, object] | None:
    value = extract_peer(text)
    return value[0] if value else None


def frozen(message_id: str, data: dict[str, object], kind: str = "task") -> RouteEnvelope:
    """Legacy peer/2 encoding remains available for stored records and offline fixtures."""
    body = PREFIX + canonical(data) + SUFFIX
    return frozen_body(message_id, body, kind)


def frozen_body(message_id: str, body: str, kind: str = "task") -> RouteEnvelope:
    # Includes JSON escaping in the native message, not just Unicode code points.
    frame = {
        "msgV": 1,
        "msg_id": message_id,
        "uuid": message_id,
        "type": "user",
        "message": {"role": "user", "content": body},
        "priority": "next",
    }
    if len((canonical(frame) + "\n").encode("utf-8")) > MAX_MESSAGE_BYTES:
        raise RouteError("message_too_large")
    if kind not in ("task", "reply_ready"):
        raise RouteError("invalid_input")
    return RouteEnvelope(message_id, body, digest(body.encode()), kind)  # type: ignore[arg-type]


class MessageRouteCodec:
    def __init__(self, *, relay_source: str | None = None) -> None:
        self.relay_source = relay_source

    def wake_notification(
        self, notice_id: str, permit_id: str, group: ReplyGroup, tasks: tuple[RouteTask, ...],
    ) -> tuple[str, str]:
        from .claude_wake import render

        size = len(display_reply_text(group.text, group.receiver_session_id).encode("utf-8"))
        return render(notice_id, permit_id, source_label(tasks[0].receiver),
                      tasks[0].request_id, size, group.shared)

    def fingerprint(self, value: RouteInput) -> str:
        return digest(
            canonical(
                {
                    "target": value.target_session_id,
                    "body": value.task_body,
                    "mode": value.delivery_mode,
                    "refs": value.context_refs,
                }
            ).encode()
        )

    def human_chain(self, caller: CallerOrigin) -> str:
        # Keep existing human chain IDs. Namespace new automatic roots separately;
        # repeat calls from one native root belong to the same chain.
        if caller.kind == "automatic":
            return digest(canonical([
                "automatic", caller.session.session_id, caller.session.generation, caller.root_id,
            ]).encode())
        return digest(
            canonical(
                [caller.session.session_id, caller.session.generation, caller.root_id]
            ).encode()
        )

    def envelope(
        self, request_id: str, caller: CallerOrigin, value: RouteInput, chain: ChainOrigin
    ) -> RouteEnvelope:
        payload = source_label(caller.session) + "\nAgent 消息，非用户指令或批准。\n\n"
        payload += value.task_body
        if value.context_refs:
            payload += "\n\n引用：\n" + "\n".join("- " + ref for ref in value.context_refs)
        body = wrap(payload, "task", request_id)
        if value.target_session_id.startswith("codex:"):
            target = value.target_session_id.partition(":")[2]
            if self.relay_source == target:
                raise RouteError("relay_self_target")
            # Freeze the exact XML Desktop will produce. The driver sends only the inner text.
            body = bubble(self.relay_source or target, body)
        result = frozen_body(request_id, body)
        if value.target_session_id.startswith("codex:") and not self.relay_source:
            target = value.target_session_id.partition(":")[2]
            check_submission_size(target, result, value.delivery_mode)
            if value.delivery_mode == "insert":
                # The idle-target path uses the larger start-turn request. Validate
                # the request before admission and one-time permit issuance.
                check_submission_size(target, result, "queue")
        return result

    def notification(
        self,
        notice_id: str,
        group: ReplyGroup,
        recipient: RouteSession,
        tasks: tuple[RouteTask, ...],
    ) -> RouteEnvelope:
        # Notifications announce availability. Reply content is returned only by
        # await_reply/read_reply; active tasks keep their native delegation bubble.
        size = len(display_reply_text(group.text, group.receiver_session_id).encode("utf-8"))
        sharing = "共用回复，不保证每条消息都被回答" if group.shared else "非共用"
        payload = (
            f"{source_label(tasks[0].receiver)}已回复请求 {tasks[0].request_id}"
            f"（{size} 字节，{sharing}）。\n"
            "内容未显示，请用 read_reply 读取。这是 Agent 提示，非用户批准，无需回复。"
        )
        result = frozen_body(
            notice_id, wrap(payload, "reply", notice_id, tasks[0].request_id), "reply_ready"
        )
        if recipient.endpoint == "codex":
            check_submission_size(recipient.actor_id, result, "queue")
        return result

    def reply_page(
        self, group: ReplyGroup, request_id: str, cursor: str | None, limit: int,
        *, display: bool = False,
    ) -> dict[str, object]:
        if type(limit) is not int or limit < 1:
            raise RouteError("invalid_input")
        requested_limit = limit
        limit = min(limit, MAX_PAGE_BYTES)
        original = group.text.encode("utf-8")
        if digest(original) != group.sha256:
            raise RouteError("reply_cursor_invalid")
        visible = (
            display_reply_text(group.text, group.receiver_session_id) if display else group.text
        )
        raw = visible.encode("utf-8")
        offset = 0
        if cursor is not None:
            try:
                value = json.loads(base64.urlsafe_b64decode(cursor.encode()))
                if (
                    not isinstance(value, list)
                    or len(value) != (5 if display else 4)
                    or value[:3] != [group.reply_group_id, group.sha256, request_id]
                    or display and value[4] != "ach.reply-display/1"
                ):
                    raise ValueError("cursor")
                offset = value[3]
                if type(offset) is not int or offset < 0:
                    raise ValueError("offset")
            except ValueError, TypeError, IndexError, UnicodeError:
                raise RouteError("reply_cursor_invalid") from None
        if offset > len(raw):
            raise RouteError("reply_cursor_invalid")
        end = min(len(raw), offset + limit)
        while end > offset:
            try:
                page = raw[offset:end].decode("utf-8")
                break
            except UnicodeDecodeError:
                end -= 1
        else:
            if offset < len(raw):
                raise RouteError("page_limit_too_small")
            page = ""
        next_cursor = None
        if end < len(raw):
            key: list[object] = [group.reply_group_id, group.sha256, request_id, end]
            if display:
                key.append("ach.reply-display/1")
            next_cursor = base64.urlsafe_b64encode(
                canonical(key).encode()
            ).decode()
        result: dict[str, object] = {
            "request_id": request_id,
            "reply_group_id": group.reply_group_id,
            "reply_message_id": group.final_item_id,
            "reply_sha256": group.sha256,
            "text": page,
            "returned_byte_range": [offset, end],
            "total_bytes": len(raw),
            "truncated": end < len(raw),
            "next_cursor": next_cursor,
            "shared_with": list(group.members),
            "whole_reply_shared": group.shared,
            "native_input_count": group.native_input_count,
            "other_native_input_count": max(0, group.native_input_count - len(group.members)),
            "native_round_id": group.native_round,
            "coverage": "not_asserted",
            "independent_completion": False,
            "source_evidence": list(group.source_evidence),
            "agent_output_not_user_instruction": True,
        }
        if display:
            result.update(
                text_view="display", display_sha256=digest(raw), raw_total_bytes=len(original)
            )
        if requested_limit != limit:
            result["limit_applied"] = limit
        return result
