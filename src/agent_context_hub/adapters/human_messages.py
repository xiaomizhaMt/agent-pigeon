"""Recognize positive native human provenance without executing or retaining the text."""

import hashlib
import json

from agent_context_hub.domain.human_messages import HumanEvent
from agent_context_hub.domain.message_routes import RouteError, RouteSession

from .message_rounds import (
    claude_prompt,
    content_text,
    direct_android_turn,
    explicit_user_provenance,
    items,
    manual_attribution,
    obj,
    unparented_resume,
)


def _human_hash(value: object) -> str:
    text = content_text(value)
    raw = text if text else json.dumps(value, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def human_event(
    session: RouteSession,
    record: dict[str, object],
    turns: dict[str, dict[str, object]],
    start: int,
    end: int,
    record_hash: str,
) -> HumanEvent | None:
    mid: object = None
    body: object = None
    allow_record_identity = False
    if session.endpoint == "claude":
        if record.get("sessionId") != session.native_id or record.get("isSidechain") is True:
            return None
        attachment = obj(record.get("attachment"))
        if record.get("type") == "attachment" and attachment.get("type") == "queued_command":
            if (
                attachment.get("commandMode") != "prompt"
                or obj(attachment.get("origin")).get("kind") != "human"
                or attachment.get("humanTurn") is not True
            ):
                return None
            mid, body = attachment.get("source_uuid"), attachment.get("prompt")
        elif (
            claude_prompt(record)
            and obj(record.get("origin")).get("kind") == "human"
            and record.get("isMeta") in (None, False)
            and record.get("promptSource") in (None, "sdk", "human", "user")
            and record.get("turnOrigin") in (None, "human", "user")
        ):
            mid, body = record.get("uuid"), obj(record.get("message")).get("content")
            allow_record_identity = True
        else:
            return None
    else:
        data = obj(record.get("payload"))
        turn = data.get("turn_id")
        if record.get("type") == "event_msg" and data.get("type") == "task_started":
            if isinstance(turn, str):
                source = obj(data.get("turn_attribution"))
                turns[turn] = {
                    k: source.get(k)
                    for k in (
                        "turn_trigger",
                        "turn_id",
                        "root_turn_id",
                        "parent_turn_id",
                        "initiating_agent_path",
                    )
                }
                while len(turns) > 128:
                    del turns[next(iter(turns))]
            return None
        if record.get("type") != "response_item":
            return None
        meta = obj(data.get("internal_chat_message_metadata_passthrough"))
        turn = meta.get("turn_id")
        if not isinstance(turn, str):
            return None
        if (
            data.get("type") == "function_call_output"
            and data.get("namespace")
            in (
                "codex_app",
                "agent_context_hub",
            )
            and data.get("name") in ("peer_message", "send_message_to_thread")
        ):
            turns.setdefault(turn, {})["input_seen"] = True
            return None
        if data.get("type") != "message" or data.get("role") != "user":
            return None
        if meta.get("source") in (
            "agent",
            "delegation",
            "system",
            "tool",
            "automation",
            "schedule",
        ):
            return None
        kinds = meta.get("content_item_kinds")
        positive = any(isinstance(k, str) and k.startswith("user.") for k in items(kinds))
        attribution = turns.get(turn, {})
        if not positive:
            return None
        if not attribution.get("turn_trigger"):
            raise RouteError("human_origin_unverified")
        resumed_input = unparented_resume(attribution, turn)
        android_input = direct_android_turn(attribution, turn)
        if attribution.get("turn_trigger") == "remote_android" and (
            not android_input or not explicit_user_provenance(meta)
        ):
            return None
        if resumed_input and not explicit_user_provenance(meta):
            return None
        # An automatic turn's initial user-shaped prompt is not personal input.
        # A later positive user.* item is a human steering message, not its peer root.
        initial_automatic = (
            bool(attribution)
            and not manual_attribution(attribution)
            and not attribution.get("input_seen")
            and not resumed_input
            and not android_input
        )
        turns.setdefault(turn, {})["input_seen"] = True
        if initial_automatic:
            return None
        mid, body = data.get("id"), data.get("content")
        allow_record_identity = True
    native_id = True
    if mid is None and allow_record_identity:
        # The reader and cursor transaction pin the original file identity and byte boundary.
        mid = f"record:{start}:{end}:{record_hash}"
        native_id = False
    if not isinstance(mid, str) or not mid or len(mid) > 512:
        raise RouteError("human_message_id_unverified")
    timestamp = record.get("timestamp")
    return HumanEvent(
        mid,
        _human_hash(body),
        start,
        end,
        record_hash,
        timestamp if isinstance(timestamp, str) else None,
        native_id,
    )
