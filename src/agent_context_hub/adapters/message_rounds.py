"""Pure native input/round correlation. A reply never proves business-task coverage."""

import hashlib
import json
import xml.etree.ElementTree as ET
from bisect import bisect_left
from typing import cast

from agent_context_hub.domain.message_routes import (
    INTERRUPTED_REASONS,
    PERMIT_CLAUDE_CLI,
    POSSIBLE_INTERRUPTION,
    CallerOrigin,
    OriginKind,
    ReplyGroup,
    RouteError,
    RouteObservation,
    RouteSession,
    RouteTask,
)

from .codex_delegation import unbubble
from .compact_peer import memory_citation_span
from .route_envelope import digest, extract_peer
from .version_numbers import same_version

Record = tuple[dict[str, object], dict[str, object]]


def obj(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def items(value: object) -> list[object]:
    return cast(list[object], value) if isinstance(value, list) else []


def manual_attribution(value: dict[str, object]) -> bool:
    return (
        value.get("turn_trigger")
        in ("composer", "queue", "edit_user_message", "send_user_message_async_question")
        and value.get("parent_turn_id") is None
        and value.get("initiating_agent_path") is None
    )


def unparented_resume(value: dict[str, object], turn: str) -> bool:
    return (
        value.get("turn_trigger") == "resume_interrupted_task"
        and value.get("turn_id") == turn
        and value.get("root_turn_id") == turn
        and value.get("parent_turn_id") is None
        and value.get("initiating_agent_path") is None
    )


def direct_android_turn(value: dict[str, object], turn: str) -> bool:
    """Android is a user entry point only with separate positive user-item provenance."""
    return (
        value.get("turn_trigger") == "remote_android"
        and value.get("turn_id") == turn
        and value.get("root_turn_id") == turn
        and value.get("parent_turn_id") is None
        and value.get("initiating_agent_path") is None
    )


def explicit_user_provenance(metadata: dict[str, object]) -> bool:
    kinds = items(metadata.get("content_item_kinds"))
    sources = items(metadata.get("content_item_metadata"))
    if not kinds or len(kinds) != len(sources) or metadata.get("source") not in (None, "user"):
        return False
    return any(
        isinstance(kind, str)
        and kind.startswith("user.")
        and obj(obj(source).get("provenance")).get("type") == "user"
        for kind, source in zip(kinds, sources, strict=True)
    )


def content_text(value: object) -> str:
    if isinstance(value, str):
        return value
    return "".join(
        str(obj(b).get("text", ""))
        for b in items(value)
        if obj(b).get("type") in ("text", "input_text", "output_text")
    )


def contains_once(text: object, body: str) -> bool:
    if not isinstance(text, str) or not body:
        return False
    start = text.find(body)
    return start >= 0 and text.find(body, start + 1) < 0


def claude_prompt(record: dict[str, object]) -> bool:
    message = obj(record.get("message"))
    return (
        record.get("type") == "user"
        and message.get("role") == "user"
        and "toolUseResult" not in record
        and "sourceToolAssistantUUID" not in record
        and not any(obj(b).get("type") == "tool_result" for b in items(message.get("content")))
    )


def _claude_attachment_root(
    by_uuid: dict[str, list[Record]], attachment_id: str, session_id: str
) -> str | None:
    uid: object = attachment_id
    seen: set[str] = set()
    while isinstance(uid, str) and uid and uid not in seen:
        candidates = by_uuid.get(uid)
        if not candidates:
            return None
        record, proof = candidates[0]
        if len(candidates) > 1:
            # Comparison uses the hash of the original line, independent of its byte offset.
            sha = proof.get("sha256")
            if (
                not isinstance(sha, str) or len(sha) != 64
                or any(other != record or p.get("sha256") != sha for other, p in candidates[1:])
            ):
                raise RouteError("native_input_ambiguous")
        if record.get("sessionId") != session_id or record.get("isSidechain") is True:
            return None
        if claude_prompt(record):
            return uid
        seen.add(uid)
        uid = record.get("parentUuid")
    return None


def claude_input(task: RouteTask, rows: tuple[Record, ...]) -> tuple[str, str, str] | None:
    matches: list[tuple[str, str, str]] = []
    by_uuid: dict[str, list[Record]] | None = None
    for record, _ in rows:
        if record.get("sessionId") != task.receiver.native_id or record.get("isSidechain") is True:
            continue
        message, origin = obj(record.get("message")), obj(record.get("origin"))
        uid = record.get("uuid")
        if (
            claude_prompt(record)
            and origin.get("kind") == "peer"
            and origin.get("msg_id") == task.envelope.message_id
            and isinstance(uid, str)
            and uid
        ):
            valid = (
                origin["body"] == task.envelope.body
                if "body" in origin
                else contains_once(message.get("content"), task.envelope.body)
            )
            if not valid:
                raise RouteError("native_body_mismatch")
            matches.append((uid, uid, "queue"))
        attachment = obj(record.get("attachment"))
        source = obj(attachment.get("origin"))
        if (
            record.get("type") != "attachment"
            or attachment.get("type") != "queued_command"
            or attachment.get("commandMode") != "prompt"
            or source.get("kind") != "peer"
        ):
            continue
        message_id = source.get("msg_id")
        if message_id is None:
            message_id = attachment.get("source_uuid")
        if message_id != task.envelope.message_id:
            continue
        if ("body" in source and source["body"] != task.envelope.body) or not contains_once(
            attachment.get("prompt"), task.envelope.body
        ):
            raise RouteError("native_body_mismatch")
        if not isinstance(uid, str) or not uid:
            continue
        if by_uuid is None:
            by_uuid = {}
            for row in rows:
                row_id = row[0].get("uuid")
                if isinstance(row_id, str) and row_id:
                    by_uuid.setdefault(row_id, []).append(row)
        root = _claude_attachment_root(by_uuid, uid, task.receiver.native_id)
        if root is not None:
            matches.append((root, uid, "insert"))
    if len(matches) > 1:
        raise RouteError("native_input_ambiguous")
    return matches[0] if matches else None


def codex_input(task: RouteTask, rows: tuple[Record, ...]) -> tuple[str, str, str] | None:
    found: dict[str, str] = {}
    relay_source = task.anchor.get("relay_source_id")
    for record, evidence in rows:
        data = obj(record.get("payload"))
        if record.get("type") != "response_item" or data.get("type") != "function_call_output":
            continue
        output = data.get("output")
        if not contains_once(output, task.envelope.body):
            continue
        if data.get("namespace") == "agent_context_hub" and data.get("name") == "peer_message":
            if output != task.envelope.body or unbubble(task.envelope.body) is not None:
                raise RouteError("native_body_mismatch")
        elif data.get("namespace") == "codex_app" and data.get("name") == "send_message_to_thread":
            if not isinstance(output, str) or len(output) > 65536 or "<!" in output:
                raise RouteError("native_input_unqualified")
            bridge = unbubble(task.envelope.body)
            if bridge is not None:
                # A relay has a real, pinned executor. Historical links stay receiver-bound.
                expected_link = task.receiver.actor_id
                if relay_source is not None:
                    at, floor = evidence.get("start"), task.anchor.get("size")
                    if (
                        not isinstance(relay_source, str) or not task.permit_id
                        or not task.anchor.get("desktop_relay_v1")
                        or relay_source == task.receiver.actor_id
                        or type(at) is not int or type(floor) is not int or at < floor
                        or digest(task.envelope.body.encode()) != task.envelope.body_sha256
                    ):
                        raise RouteError("native_origin_mismatch")
                    expected_link = relay_source
                if output != task.envelope.body or bridge[0] != expected_link:
                    raise RouteError("native_origin_mismatch")
            else:
                # Preserve old native-delegation sample receipts and their source check.
                try:
                    parsed = ET.fromstring(output)
                except ET.ParseError:
                    raise RouteError("native_input_unqualified") from None
                expected = task.anchor.get("native_source_id")
                if expected is None and task.sender.endpoint == "codex":
                    expected = task.sender.actor_id
                if (
                    parsed.tag != "codex_delegation"
                    or parsed.findtext("input") != task.envelope.body
                    or not expected
                    or parsed.findtext("source_thread_id") != expected
                ):
                    raise RouteError("native_origin_mismatch")
        else:
            raise RouteError("native_input_unqualified")
        turn = obj(data.get("internal_chat_message_metadata_passthrough")).get("turn_id")
        uid = data.get("id")
        if not isinstance(uid, str) or not isinstance(turn, str):
            raise RouteError("native_input_unqualified")
        mirrors = []
        for other, _ in rows:
            payload = obj(other.get("payload"))
            item = obj(payload.get("item"))
            if (
                other.get("type") == "event_msg"
                and payload.get("type") == "item_completed"
                and item.get("id") == uid
            ):
                if (
                    payload.get("thread_id") != task.receiver.actor_id
                    or payload.get("turn_id") != turn
                    or item.get("output") != output
                    or item.get("type") != "FunctionCallOutput"
                    or item.get("namespace") != data.get("namespace")
                    or item.get("name") != data.get("name")
                ):
                    raise RouteError("native_input_conflict")
                mirrors.append(other)
        started = any(
            obj(r.get("payload")).get("type") == "task_started"
            and obj(r.get("payload")).get("turn_id") == turn
            for r, _ in rows
        )
        if mirrors and started:
            if uid in found and found[uid] != turn:
                raise RouteError("native_input_conflict")
            found[uid] = turn
    if len(found) > 1:
        raise RouteError("native_input_ambiguous")
    return (next(iter(found.values())), next(iter(found)), "queue") if found else None


def claude_final(
    rows: tuple[Record, ...], root: str
) -> tuple[str, str, tuple[dict[str, object], ...]] | None:
    descendants = {root}
    pending: set[str] = set()
    pieces: dict[str, dict[str, tuple[str, dict[str, object]]]] = {}
    terminal: dict[str, tuple[str, dict[str, object]]] = {}
    endings: dict[str, dict[str, object]] = {}
    for record, evidence in rows:
        if record.get("parentUuid") not in descendants or record.get("isSidechain") is True:
            continue
        if claude_prompt(record):
            continue
        uid = str(record.get("uuid", ""))
        if uid:
            descendants.add(uid)
        if record.get("isCompactSummary") or record.get("subtype") == "compact_boundary":
            raise RouteError("native_compaction_unknown")
        message = obj(record.get("message"))
        for block in items(message.get("content")):
            part = obj(block)
            if part.get("type") == "tool_use":
                pending.add(str(part.get("id")))
            elif part.get("type") == "tool_result":
                pending.discard(str(part.get("tool_use_id")))
        if message.get("role") == "assistant":
            message_id = str(message.get("id", uid))
            value = content_text(message.get("content"))
            if value:
                group = pieces.setdefault(message_id, {})
                if uid in group and group[uid][0] != value:
                    raise RouteError("native_final_conflict")
                group.setdefault(uid, (value, evidence))
            if message.get("stop_reason") == "end_turn":
                terminal[message_id] = uid, evidence
        if record.get("type") == "system" and record.get("subtype") == "stop_hook_summary":
            if record.get("preventedContinuation") is True:
                raise RouteError("hook_interrupted")
            if record.get("preventedContinuation") is False:
                endings[str(record.get("parentUuid"))] = evidence
    if len(terminal) != 1 or pending:
        return None
    message_id, (uid, end_proof) = next(iter(terminal.items()))
    parts = pieces.get(message_id, {})
    if uid not in endings or not parts:
        return None
    text = "".join(value for value, _ in parts.values())
    proof = tuple(e for _, e in parts.values()) + (end_proof, endings[uid])
    return uid, text, proof


def codex_completion_matches(text: str, summary: object) -> bool:
    if summary is None or summary == text:
        return True
    span = memory_citation_span(text)
    return (
        isinstance(summary, str)
        and span is not None
        and summary == text[: span[0]] + text[span[1] :]
    )


def codex_final(
    rows: tuple[Record, ...], turn: str
) -> tuple[str, str, tuple[dict[str, object], ...]] | None:
    finals: dict[str, tuple[str, dict[str, object]]] = {}
    endings: list[Record] = []
    for record, evidence in rows:
        data = obj(record.get("payload"))
        if (
            record.get("type") == "response_item"
            and data.get("type") == "message"
            and data.get("role") == "assistant"
            and data.get("phase") in ("final", "final_answer")
            and obj(data.get("internal_chat_message_metadata_passthrough")).get("turn_id") == turn
        ):
            uid, text = data.get("id"), content_text(data.get("content"))
            if isinstance(uid, str) and text:
                if uid in finals and finals[uid][0] != text:
                    raise RouteError("native_final_conflict")
                finals[uid] = text, evidence
        if (
            record.get("type") == "event_msg"
            and data.get("turn_id") == turn
            and data.get("type") == "task_complete"
        ):
            endings.append((data, evidence))
    if len(finals) != 1 or not endings:
        return None
    uid, (text, proof) = next(iter(finals.items()))
    if any(
        not codex_completion_matches(text, data.get("last_agent_message")) for data, _ in endings
    ):
        raise RouteError("native_final_conflict")
    return uid, text, (proof, endings[-1][1])


def claude_input_count(rows: tuple[Record, ...], root: str) -> int:
    index = {str(r["uuid"]): r for r, _ in rows if isinstance(r.get("uuid"), str)}
    found = {root}
    for record, _ in rows:
        attachment = obj(record.get("attachment"))
        if attachment.get("type") != "queued_command":
            continue
        parent = str(record.get("parentUuid"))
        seen: set[str] = set()
        while parent in index and parent not in seen:
            if parent == root:
                found.add(str(attachment.get("source_uuid", record.get("uuid"))))
                break
            seen.add(parent)
            parent = str(index[parent].get("parentUuid"))
    return len(found)


def _codex_interruption(
    task: RouteTask, rows: tuple[Record, ...], root: str | None, native_input: str | None
) -> str | None:
    seen_input = aborted = completed = resumed = False
    anchor_size = task.anchor.get("size")
    for record, proof in rows:
        payload = obj(record.get("payload"))
        if (
            record.get("type") == "response_item" and native_input
            and payload.get("id") == native_input
        ):
            seen_input = True
        if record.get("type") != "event_msg":
            continue
        turn, event = payload.get("turn_id"), payload.get("type")
        if root and turn == root:
            if event == "task_complete":
                completed = True
            elif event == "turn_aborted" and seen_input:
                aborted = True
        elif event == "task_started" and isinstance(turn, str) and turn:
            start = proof.get("start")
            if (
                type(start) is int and type(anchor_size) is int and start >= anchor_size
                and (native_input is None or seen_input)
                and unparented_resume(obj(payload.get("turn_attribution")), turn)
            ):
                resumed = True
    if completed:
        return None
    if aborted:
        return "native_round_aborted"
    return POSSIBLE_INTERRUPTION if resumed else None


def _claude_interruption(
    task: RouteTask, rows: tuple[Record, ...], root: str, native_input: str
) -> str | None:
    branch: set[str] = set()
    api_errors: set[str] = set()
    versioned_errors: set[str] = set()
    retried: set[str] = set()
    ends: set[str] = set()
    hooks: set[str] = set()
    peer_root = seen_input = False
    last_assistant: str | None = None
    version = task.anchor.get(PERMIT_CLAUDE_CLI)
    for record, _ in rows:
        if record.get("sessionId") != task.receiver.native_id or record.get("isSidechain") is True:
            continue
        uid, parent = record.get("uuid"), record.get("parentUuid")
        if not isinstance(uid, str) or not uid:
            continue
        if uid in branch:
            return None
        if uid == root and claude_prompt(record):
            branch.add(root)
            peer_root = obj(record.get("origin")).get("kind") == "peer"
            seen_input = native_input == root
            continue
        if not isinstance(parent, str) or parent not in branch:
            continue
        if claude_prompt(record):
            if (
                parent in versioned_errors and record.get("isSidechain") is False
                and not record.get("isMeta") and "turnCompanion" not in record
                and not record.get("isCompactSummary")
                and obj(record.get("origin")).get("kind") == "human"
                and same_version(version, record.get("version"))
            ):
                retried.add(parent)
            continue  # A successor prompt begins a different branch for reply observation.
        branch.add(uid)
        seen_input = seen_input or uid == native_input
        message = obj(record.get("message"))
        if record.get("type") == "assistant" and message.get("role") == "assistant":
            last_assistant = uid
            if message.get("stop_reason") == "end_turn":
                ends.add(uid)
            error = record.get("error")
            if (
                seen_input and record.get("isSidechain") is False
                and record.get("isApiErrorMessage") is True
                and message.get("model") == "<synthetic>"
                and isinstance(error, str) and error.strip()
            ):
                api_errors.add(uid)
                if same_version(version, record.get("version")):
                    versioned_errors.add(uid)
        elif (
            record.get("type") == "system" and record.get("subtype") == "stop_hook_summary"
            and record.get("preventedContinuation") is False
        ):
            hooks.add(parent)
    if not ends.isdisjoint(hooks):
        return None
    if peer_root and last_assistant in retried:
        return "native_round_api_error"
    return POSSIBLE_INTERRUPTION if api_errors else None


def _interruption_reason(
    task: RouteTask, rows: tuple[Record, ...], root: str | None, native_input: str | None,
    mode: str | None,
) -> str | None:
    if not task.tracks_interruption or task.state != "awaiting_reply" or not task.permit_id:
        return None
    if task.receiver.endpoint == "codex":
        reason = _codex_interruption(task, rows, root, native_input)
    elif root and native_input:
        reason = _claude_interruption(task, rows, root, native_input)
    else:
        return None
    if reason in INTERRUPTED_REASONS and not task.may_close_round(root, native_input, mode):
        return None
    return reason


def _after_input(
    task: RouteTask, rows: tuple[Record, ...], root: str, item: str
) -> bool:
    """Only report assistant output attributable to this input, never general busy state."""
    if task.has_activity(root, item):
        return False
    if task.receiver.endpoint == "codex":
        # codex_input already verified the mirror and task_started event. For a busy
        # insert, an earlier assistant message in this same turn is not evidence.
        seen = False
        for row, _ in rows:
            if row.get("type") != "response_item":
                continue
            payload = obj(row.get("payload"))
            if payload.get("id") == item:
                seen = True
            elif (
                seen and payload.get("type") == "message" and payload.get("role") == "assistant"
                and obj(payload.get("internal_chat_message_metadata_passthrough")).get("turn_id")
                == root
            ):
                return True
        return False
    if task.receiver.endpoint != "claude":
        return False
    # Only count replies descending from the matched item, including attached inputs.
    descendants: set[str] = set()
    for row, _ in rows:
        if row.get("sessionId") != task.receiver.native_id or row.get("isSidechain") is True:
            continue
        uid = row.get("uuid")
        if not isinstance(uid, str) or not uid:
            continue
        if uid == item:
            descendants.add(item)
            continue
        parent = row.get("parentUuid")
        if not isinstance(parent, str) or parent not in descendants or claude_prompt(row):
            continue
        if row.get("isApiErrorMessage") or row.get("isCompactSummary"):
            continue
        descendants.add(uid)
        if row.get("type") == "assistant" and obj(row.get("message")).get("role") == "assistant":
            return True
    return False


def observe_rounds(
    tasks: tuple[RouteTask, ...], rows: tuple[Record, ...], now: float
) -> tuple[RouteObservation, ...]:
    if not tasks:
        return ()
    # Shared decoding may start before a newer permit's own observation window.
    offsets = (
        [cast(int, proof["start"]) for _, proof in rows]
        if len(tasks) > 1 and any(type(t.anchor.get("read_from")) is int for t in tasks)
        else []
    )

    def window_for(task: RouteTask) -> tuple[Record, ...]:
        start = task.anchor.get("read_from")
        return rows[bisect_left(offsets, start):] if offsets and type(start) is int else rows

    matches: dict[str, tuple[str, str, str]] = {}
    failures: dict[str, str] = {}
    for task in tasks:
        try:
            found = (claude_input if task.receiver.endpoint == "claude" else codex_input)(
                task, window_for(task)
            )
            if found:
                matches[task.request_id] = found
        except RouteError as exc:
            failures[task.request_id] = exc.code
    result = []
    for task in tasks:
        if task.request_id in failures:
            result.append(RouteObservation(task.request_id, "unknown", failures[task.request_id]))
            continue
        found = matches.get(task.request_id)
        window = window_for(task)
        if found is None:
            hint = _interruption_reason(task, window, None, None, None)
            pending_reason = hint or task.reason or "native_input_pending"
            if pending_reason == POSSIBLE_INTERRUPTION:
                result.append(
                    RouteObservation(
                        task.request_id, task.state, pending_reason, task.native_round,
                        task.native_input, task.actual_mode,
                    )
                )
            else:
                result.append(RouteObservation(task.request_id, task.state, pending_reason))
            continue
        root, native_input, mode = found
        members = tuple(
            t.request_id for t in tasks if matches.get(t.request_id, (None,))[0] == root
        )
        if task.receiver.endpoint == "codex":
            # Native record order determines insertion, not the requested mode.
            order = {str(obj(r.get("payload")).get("id")): i for i, (r, _) in enumerate(rows)}
            first = min(members, key=lambda rid: order.get(matches[rid][1], 2**63))
            mode = "queue" if first == task.request_id else "insert"
            native_inputs = {
                str(obj(r.get("payload")).get("id")): i
                for i, (r, _) in enumerate(rows)
                if r.get("type") == "response_item"
                and obj(
                    obj(r.get("payload")).get("internal_chat_message_metadata_passthrough")
                ).get("turn_id")
                == root
                and (
                    (
                        obj(r.get("payload")).get("type") == "message"
                        and obj(r.get("payload")).get("role") == "user"
                    )
                    or (
                        obj(r.get("payload")).get("type") == "function_call_output"
                        and obj(r.get("payload")).get("name")
                        in ("peer_message", "send_message_to_thread")
                    )
                )
            }
            if native_inputs and native_input != min(native_inputs, key=native_inputs.__getitem__):
                mode = "insert"
            input_count = max(len(members), len(native_inputs))
        else:
            # An observed attachment stays a separate input even if its local source ID is reused.
            matched_inputs = {matches[rid][1] for rid in members}
            matched_inputs.add(root)
            input_count = max(len(members), len(matched_inputs), claude_input_count(window, root))
        try:
            final = (claude_final if task.receiver.endpoint == "claude" else codex_final)(
                window, root
            )
        except RouteError as exc:
            result.append(
                RouteObservation(task.request_id, "unknown", exc.code, root, native_input, mode)
            )
            continue
        if final is None:
            reason = _interruption_reason(task, window, root, native_input, mode)
            result.append(
                RouteObservation(
                    task.request_id,
                    "abandoned" if reason in INTERRUPTED_REASONS else "awaiting_reply",
                    reason or "native_end_pending",
                    root,
                    native_input,
                    mode,
                    assistant_activity=reason is None and _after_input(
                        task, window, root, native_input
                    ),
                )
            )
            continue
        uid, text, proof = final
        key = digest(
            json.dumps(
                [task.receiver.session_id, task.receiver.generation, root, uid],
                separators=(",", ":"),
            ).encode()
        )
        group = ReplyGroup(
            key,
            task.receiver.session_id,
            task.receiver.generation,
            root,
            uid,
            text,
            digest(text.encode()),
            members,
            proof,
            now,
            input_count,
        )
        result.append(
            RouteObservation(
                task.request_id,
                "reply_received",
                "native_mode_changed" if mode != task.mode else None,
                root,
                native_input,
                mode,
                group,
            )
        )
    return tuple(result)


def peer_reference(text: object) -> tuple[str, str, str] | None:
    parsed = extract_peer(text)
    if parsed is None:
        return None
    value, body = parsed
    body_hash = hashlib.sha256(body.encode()).hexdigest()
    kind = value.get("kind")
    rid = value.get("request_id" if kind == "task" else "notification_id")
    if kind not in ("task", "reply_ready") or not isinstance(rid, str):
        return None
    return ("peer" if kind == "task" else "notification", rid, body_hash)


def b_origin_claim(text: object) -> bool:
    """Malformed peer traffic must not silently become a fresh automatic chain."""
    candidate = content_text(text)
    return any(
        marker in candidate
        for marker in ("[ACH/3", "[agent-context-hub peer/2]", "<ach_bridge", "ACH-WAKE notice=")
    )


class CallerWindowIncomplete(RouteError):
    """A uniquely matched call has an ancestor outside the available record window."""

    def __init__(self, code: str = "caller_context_unverified") -> None:
        super().__init__(code)


def companion_human_root(
    record: dict[str, object], index: dict[str, dict[str, object]], session: RouteSession
) -> dict[str, object] | None:
    """Cross only a native image companion and its same-session attachment chain."""
    prompt = record.get("promptId")
    if (
        record.get("isMeta") is not True
        or record.get("turnCompanion") is not True
        or "origin" in record
        or not isinstance(prompt, str)
        or not prompt
        or record.get("sessionId") != session.native_id
        or record.get("isSidechain") is True
        or record.get("isCompactSummary") is True
        or record.get("promptSource") is not None
        or record.get("turnOrigin") is not None
    ):
        return None
    parent = str(record.get("parentUuid"))
    seen = {str(record.get("uuid"))}
    for _ in range(32):
        current = index.get(parent)
        if current is None:
            raise CallerWindowIncomplete("origin_chain_unverified")
        if parent in seen:
            return None
        seen.add(parent)
        if current.get("sessionId") != session.native_id or current.get("isSidechain") is True:
            return None
        if claude_prompt(current):
            return (
                current
                if (
                    current.get("promptId") == prompt
                    and obj(current.get("origin")).get("kind") == "human"
                    and current.get("isMeta") in (None, False)
                    and current.get("isCompactSummary") is not True
                    and current.get("promptSource") in ("sdk", "human", "user")
                    and current.get("turnOrigin") in ("human", "user")
                    and bool(items(current.get("imagePasteIds")))
                    and any(
                        obj(b).get("type") == "image"
                        for b in items(obj(current.get("message")).get("content"))
                    )
                )
                else None
            )
        if (
            current.get("type") != "attachment"
            or obj(current.get("attachment")).get("type") == "queued_command"
            or current.get("promptId") not in (None, prompt)
        ):
            return None
        parent = str(current.get("parentUuid"))
    return None


def claude_caller(
    session: RouteSession,
    rows: tuple[Record, ...],
    tool: str,
    arguments: dict[str, object],
) -> CallerOrigin:
    index = {str(r["uuid"]): r for r, _ in rows if isinstance(r.get("uuid"), str)}
    resolved = {
        str(obj(b).get("tool_use_id"))
        for r, _ in rows
        for b in items(obj(r.get("message")).get("content"))
        if obj(b).get("type") == "tool_result"
    }
    calls = []
    for record, _ in rows:
        if record.get("sessionId") != session.native_id or record.get("isSidechain") is True:
            continue
        for value in items(obj(record.get("message")).get("content")):
            block = obj(value)
            name = block.get("name")
            if (
                block.get("type") == "tool_use"
                and isinstance(name, str)
                and name.endswith("__" + tool)
                and str(block.get("id")) not in resolved
                and arguments_match(tool, obj(block.get("input")), arguments)
            ):
                calls.append((record, block))
    if len(calls) != 1:
        raise RouteError("caller_context_unverified")
    current, block = calls[0]
    seen: set[str] = set()
    peers: list[tuple[str, str, str]] = []
    wake_inputs = []
    root_id = ""
    kind = "unknown"
    while current and str(current.get("uuid")) not in seen:
        if current.get("sessionId") != session.native_id or current.get("isSidechain") is True:
            raise RouteError("caller_context_unverified")
        seen.add(str(current.get("uuid")))
        attachment = obj(current.get("attachment"))
        if attachment.get("type") == "queued_command":
            peer = peer_reference(attachment.get("prompt"))
            if obj(attachment.get("origin")).get("kind") == "peer":
                if peer is None:
                    if b_origin_claim(attachment.get("prompt")):
                        raise RouteError("origin_chain_unverified")
                else:
                    peers.append(peer)
        if claude_prompt(current):
            if current.get("isMeta") is True and current.get("turnCompanion") is True:
                root = companion_human_root(current, index, session)
                if root is None:
                    raise RouteError("origin_chain_unverified")
                current = root
                continue
            root_id = str(current.get("uuid"))
            origin = obj(current.get("origin"))
            if origin.get("kind") == "task-notification" and "ACH-WAKE notice=" in content_text(
                obj(current.get("message")).get("content")
            ):
                from .claude_wake import reference

                wake = reference(session, rows, current)
                if wake is None:
                    raise RouteError("origin_chain_unverified")
                wake_inputs.append(wake)
                peers.append(("notification", wake.notification_id, wake.body_sha256))
            elif origin.get("kind") == "peer":
                text = obj(current.get("message")).get("content")
                peer = peer_reference(text)
                if peer is None:
                    if b_origin_claim(text):
                        raise RouteError("origin_chain_unverified")
                    kind = "automatic"
                else:
                    peers.append(peer)
            elif (
                origin.get("kind") == "human"
                and current.get("isMeta") in (None, False)
                and current.get("promptSource") in (None, "sdk", "human", "user")
                and current.get("turnOrigin") in (None, "human", "user")
            ):
                kind = "human"
            else:
                # This native automatic root can start a chain, but is never a human
                # quota-reset event. Its record ID groups all calls from this root.
                if b_origin_claim(obj(current.get("message")).get("content")):
                    raise RouteError("origin_chain_unverified")
                kind = "automatic"
            break
        if current.get("type") in ("system", "summary") and current.get("parentUuid") is None:
            root_id, kind = str(current.get("uuid")), "automatic"
            break
        parent = current.get("parentUuid")
        if isinstance(parent, str) and parent and parent not in index:
            raise CallerWindowIncomplete()
        current = index.get(str(parent), {})
    if not root_id:
        raise RouteError("caller_context_unverified")
    if peers:
        kinds = {p[0] for p in peers}
        if len(kinds) != 1:
            raise RouteError("origin_chain_ambiguous", tuple(p[1] for p in peers))
        kind = next(iter(kinds))
    if kind not in ("human", "automatic", "peer", "notification"):
        raise RouteError("caller_context_unverified")
    return CallerOrigin(
        session,
        str(block.get("id")),
        root_id,
        cast(OriginKind, kind),
        tuple(p[1] for p in peers),
        tuple(p[2] for p in peers),
        tuple(wake_inputs),
    )


def arguments_match(tool: str, recorded: dict[str, object], actual: dict[str, object]) -> bool:
    defaults: dict[str, object] = {
        "query": None,
        "endpoint": None,
        "project_key": None,
        "runtime_status": None,
        "cursor": None,
        "limit": 20,
        "delivery_mode": "insert",
        "wait_seconds": 0,
        "context_refs": [],
        "seconds": 40,
        "last_turns": 10,
        "max_bytes": 16384,
        "include_offline": True,
        "detail": False,
    }
    if tool == "read_reply":
        defaults["limit"] = 16384
    # An already-loaded old MCP inserts queue into an omitted tool argument. Accept
    # either known proxy default only when the native call omitted this field;
    # explicit values and every other argument must still match exactly.
    if tool == "dispatch_task" and "delivery_mode" not in recorded:
        mode = actual.get("delivery_mode", "insert")
        if mode in ("queue", "insert"):
            defaults["delivery_mode"] = mode
    left, right = {**defaults, **recorded}, {**defaults, **actual}
    if left.get("context_refs") is None:
        left["context_refs"] = []
    if right.get("context_refs") is None:
        right["context_refs"] = []
    return left == right


def codex_caller(
    session: RouteSession, turn: str, rows: tuple[Record, ...], *, relay_source: str | None = None
) -> CallerOrigin:
    starts = [
        obj(r.get("payload"))
        for r, _ in rows
        if obj(r.get("payload")).get("type") == "task_started"
        and obj(r.get("payload")).get("turn_id") == turn
    ]
    if not starts:
        raise RouteError("caller_context_unverified")
    peers: dict[str, tuple[str, str, str]] = {}
    humans: list[str] = []
    explicit_humans: list[str] = []
    for record, _ in rows:
        data = obj(record.get("payload"))
        if record.get("type") != "response_item":
            continue
        metadata = obj(data.get("internal_chat_message_metadata_passthrough"))
        if metadata.get("turn_id") != turn:
            continue
        if data.get("type") == "message" and data.get("role") == "user":
            kinds = metadata.get("content_item_kinds")
            if any(isinstance(k, str) and k.startswith("user.") for k in items(kinds)):
                humans.append(str(data.get("id", turn)))
                uid = data.get("id")
                if isinstance(uid, str) and uid and explicit_user_provenance(metadata):
                    explicit_humans.append(uid)
        if data.get("type") == "function_call_output" and data.get("namespace") in (
            "codex_app",
            "agent_context_hub",
        ):
            if data.get("name") not in ("peer_message", "send_message_to_thread"):
                continue
            bridge = unbubble(data.get("output"))
            if bridge is not None and (
                bridge[0] not in (session.actor_id, relay_source)
                or data.get("namespace") != "codex_app"
                or data.get("name") != "send_message_to_thread"
            ):
                raise RouteError("origin_chain_unverified")
            value = peer_reference(data.get("output"))
            if value is None:
                if data.get("namespace") == "agent_context_hub" or b_origin_claim(
                    data.get("output")
                ):
                    raise RouteError("origin_chain_unverified")
                # Native non-bridge delegation remains Agent input, without inventing a
                # Hub parent receipt. The current native turn owns its new chain.
                continue
            peers[str(data.get("id"))] = value
    if peers:
        kinds = {v[0] for v in peers.values()}
        if len(kinds) != 1:
            raise RouteError("origin_chain_ambiguous", tuple(v[1] for v in peers.values()))
        return CallerOrigin(
            session,
            turn,
            turn,
            cast(OriginKind, next(iter(kinds))),
            tuple(v[1] for v in peers.values()),
            tuple(v[2] for v in peers.values()),
            peer_item_ids=tuple(peers),
        )
    if humans and all(manual_attribution(obj(s.get("turn_attribution"))) for s in starts):
        return CallerOrigin(session, turn, humans[0], "human")
    # These entry points require a separately verified user item, not merely a trigger name.
    if explicit_humans and all(
        unparented_resume(obj(s.get("turn_attribution")), turn)
        or direct_android_turn(obj(s.get("turn_attribution")), turn)
        for s in starts
    ):
        return CallerOrigin(session, turn, explicit_humans[0], "human")
    if any(
        obj(start.get("turn_attribution")).get("turn_trigger") == "agent_context_hub_message"
        for start in starts
    ):
        raise RouteError("origin_chain_unverified")
    return CallerOrigin(session, turn, turn, "automatic")
