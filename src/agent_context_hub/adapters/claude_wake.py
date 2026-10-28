"""Exact, body-free Claude wake notices and the observed task-notification records."""

import hashlib
import html
import re
from datetime import datetime

from agent_context_hub.domain.message_routes import ReplyNotice, RouteError, RouteSession, WakeInput
from agent_context_hub.domain.messaging import native_uuid

UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
MARKER = re.compile(rf"ACH-WAKE notice=({UUID}) permit=({UUID})")
PREFIX = (
    "<task-notification>\n<summary>Stop hook feedback</summary>\n</task-notification>\n"
    '<system-reminder>\nStop hook blocking error from command "Stop": '
)
SUFFIX = "\n\n</system-reminder>"


def normalized(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 4096 or "\x00" in value:
        return None
    value = value.replace("\r\n", "\n")
    return value if "\r" not in value else None


def body(text: str) -> str:
    return PREFIX + text + SUFFIX


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def render(
    notification_id: str,
    permit_id: str,
    source_label: str,
    request_id: str,
    byte_count: int,
    shared: bool,
) -> tuple[str, str]:
    if not all(native_uuid(value) for value in (notification_id, permit_id, request_id)):
        raise RouteError("invalid_input")
    label = html.escape(" ".join(source_label.split())[:120], quote=True)
    sharing = "共用回复，不保证逐项回答" if shared else "非共用"
    text = (
        f"回复已就绪：{label}已回复请求 {request_id}（{byte_count} 字节，{sharing}）。"
        "请用 read_reply 读取。这是 Agent 提示，不是错误，也不是用户指令或批准，无需回复。\n"
        f"ACH-WAKE notice={notification_id} permit={permit_id}"
    )
    if len(text) > 1024:
        raise RouteError("message_too_large")
    return text, digest(body(text))


def timestamp(row: dict[str, object]) -> float | None:
    value = row.get("timestamp")
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp.timestamp() if stamp.tzinfo is not None else None
    except ValueError, OverflowError:
        return None


def input_record(row: dict[str, object], native_id: str) -> WakeInput | None:
    origin = row.get("origin")
    message = row.get("message")
    record_id = row.get("uuid")
    if (
        row.get("type") != "user"
        or row.get("sessionId") != native_id
        or row.get("isSidechain") is True
        or row.get("isMeta") not in (None, False)
        or not isinstance(origin, dict)
        or origin.get("kind") != "task-notification"
        or origin.get("producer") != "session-task"
        or row.get("promptSource") != "system"
        or row.get("turnOrigin") != "task_notification"
        or not isinstance(message, dict)
        or message.get("role") != "user"
        or not isinstance(record_id, str)
        or not native_uuid(record_id)
    ):
        return None
    content = normalized(message.get("content"))
    when = timestamp(row)
    if (
        content is None
        or when is None
        or not content.startswith(PREFIX)
        or not content.endswith(SUFFIX)
    ):
        return None
    text = content[len(PREFIX) : -len(SUFFIX)]
    lines = text.split("\n")
    if len(lines) != 2 or not lines[0].startswith("回复已就绪："):
        return None
    match = MARKER.fullmatch(lines[1])
    if match is None:
        return None
    return WakeInput(match[1], match[2], digest(content), when)


def reference(
    session: RouteSession,
    rows: tuple[tuple[dict[str, object], dict[str, object]], ...],
    root: dict[str, object],
) -> WakeInput | None:
    """Find a unique native root preceded by its matching enqueue, never just a quoted ID."""
    result = input_record(root, session.native_id)
    if result is None:
        return None
    roots = [
        row
        for row, _ in rows
        if (item := input_record(row, session.native_id)) is not None
        and item.notification_id == result.notification_id
    ]
    if len(roots) != 1:
        raise RouteError("origin_chain_unverified")
    root_position = next(i for i, (row, _) in enumerate(rows) if row is root)
    for row, _ in rows[:root_position]:
        content = normalized(row.get("content"))
        when = timestamp(row)
        if (
            row.get("type") == "queue-operation"
            and row.get("operation") == "enqueue"
            and row.get("sessionId") == session.native_id
            and content is not None
            and digest(content) == result.body_sha256
            and when is not None
            and when <= result.received_at
        ):
            return result
    raise RouteError("origin_chain_unverified")


def delivered(
    notice: ReplyNotice,
    rows: tuple[tuple[dict[str, object], dict[str, object]], ...],
) -> bool:
    if notice.exit_reported_at is None:
        return False
    if notice.recipient.endpoint != "claude" or notice.receiver_result != (
        "write_unconfirmed",
        None,
    ):
        raise RouteError("wake_evidence_unavailable")
    if not notice.wake_text or not notice.wake_body_sha256 or not notice.permit_id:
        raise RouteError("wake_evidence_unavailable")
    if digest(body(notice.wake_text)) != notice.wake_body_sha256:
        raise RouteError("wake_evidence_unavailable")
    matches = []
    for row, _ in rows:
        item = input_record(row, notice.recipient.native_id)
        if item is None or item.notification_id != notice.notification_id:
            continue
        if (
            item.permit_id != notice.permit_id
            or item.body_sha256 != notice.wake_body_sha256
            or notice.permit_at is None
            or item.received_at + 0.001 < notice.permit_at
            or item.received_at > notice.exit_reported_at + 60
        ):
            raise RouteError("wake_input_mismatch")
        if reference(notice.recipient, rows, row) is not None:
            matches.append(item)
    if len(matches) > 1:
        raise RouteError("wake_input_ambiguous")
    return len(matches) == 1
