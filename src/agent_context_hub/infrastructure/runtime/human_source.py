"""Bounded handling of native log resumes and non-message compaction snapshots."""

import hashlib
import json
import os
from datetime import datetime
from typing import BinaryIO

from agent_context_hub.domain.human_messages import HumanCursor
from agent_context_hub.domain.message_routes import RouteError, RouteSession

from .route_sources import source_path

MAX_SNAPSHOT = 64 * 1024 * 1024


def source_time(value: object) -> datetime:
    try:
        if not isinstance(value, str):
            raise ValueError("timestamp")
        result = datetime.fromisoformat(value)
        if result.tzinfo is None:
            raise ValueError("timezone")
        return result
    except ValueError:
        raise RouteError("human_source_unverified") from None


def _metadata(session: RouteSession) -> tuple[str, HumanCursor]:
    path = source_path(session)
    with path.open("rb") as stream:
        stat = os.fstat(stream.fileno())
        raw = stream.readline(64 * 1024 + 1)
        try:
            row = json.loads(raw)
            payload = row["payload"]
            stamp = payload["timestamp"]
            if (
                len(raw) > 64 * 1024
                or not raw.endswith(b"\n")
                or row["type"] != "session_meta"
                or payload["id"] != session.actor_id
                or session.native_id != session.actor_id
                or session.endpoint != "codex"
            ):
                raise ValueError("identity")
            source_time(stamp)
        except (ValueError, TypeError, KeyError, RecursionError):
            raise RouteError("human_source_unverified") from None
        if path.stat().st_ino != stat.st_ino:
            raise RouteError("human_source_changed")
        return stamp, HumanCursor(
            stat.st_ino,
            len(raw),
            hashlib.sha256(raw[-2048:]).hexdigest(),
            caught_up=False,
            not_before=stamp,
        )


def resumed_cursor(previous: RouteSession, current: RouteSession) -> HumanCursor:
    """Directory lookup must already have verified the current native source path."""
    if (
        previous.endpoint != "codex"
        or current.endpoint != "codex"
        or (previous.session_id, previous.native_id, previous.generation, previous.project_key)
        != (current.session_id, current.native_id, current.generation, current.project_key)
        or previous.source_path == current.source_path
    ):
        raise RouteError("human_source_changed")
    old_stamp, old_cursor = _metadata(previous)
    new_stamp, cursor = _metadata(current)
    if cursor.inode == old_cursor.inode or source_time(new_stamp) <= source_time(old_stamp):
        raise RouteError("human_source_changed")
    return cursor


def _snapshot_prefix(raw: bytes) -> bool:
    # Read complete top-level fields only. Never match a nested/payload "type" string.
    try:
        text = raw[:4096].decode("utf-8", errors="ignore")
        decoder = json.JSONDecoder()
        index = 0
        while index < len(text) and text[index].isspace():
            index += 1
        if text[index] != "{":
            return False
        index += 1
        while True:
            while text[index].isspace():
                index += 1
            key, index = decoder.raw_decode(text, index)
            while text[index].isspace():
                index += 1
            if text[index] != ":":
                return False
            index += 1
            while text[index].isspace():
                index += 1
            value, index = decoder.raw_decode(text, index)
            if key == "type":
                return value in ("compacted", "world_state")
            while text[index].isspace():
                index += 1
            if text[index] != ",":
                return False
            index += 1
    except (ValueError, IndexError, RecursionError):
        return False


def skip_snapshot(stream: BinaryIO, raw: bytes, remaining: int) -> int | None:
    """Discard oversized non-message state with fixed memory; partial lines stay pending."""
    if not _snapshot_prefix(raw):
        raise RouteError("human_record_limit")
    total = len(raw)
    while not raw.endswith(b"\n") and total < remaining:
        raw = stream.readline(min(256 * 1024, remaining - total))
        total += len(raw)
        if total > MAX_SNAPSHOT:
            raise RouteError("human_record_limit")
        if not raw:
            break
    return total if raw.endswith(b"\n") else None
