"""Pure, anchored Mode B reply observation. Native qualifications are explicit.

An end_turn is only a candidate. Without a qualified native completion proof
the result remains pending, including normal tool flows not yet verified live.
"""

import hashlib
from dataclasses import dataclass, field
from datetime import datetime

from agent_context_hub.domain.messaging import (
    CompletionMethod,
    CompletionProof,
    MessageRecord,
    ObservedReply,
    ObserverCapabilities,
    ObserveRequest,
    PeerLabels,
    ReplyObservation,
    SourceEvidence,
    identifier,
    native_uuid,
)
from agent_context_hub.domain.messaging import (
    MessageState as S,
)

from .records import MAX_RECORD_BYTES, strict_json

# Only these UUID-less, message-less record kinds are known metadata. Unknown
# records with message-bearing fields are never discarded on this allowlist.
METADATA = frozenset(
    {
        "last-prompt",
        "cost-state",
        "custom-title",
        "ai-title",
        "agent-name",
        "mode",
        "atis-latch",
        "file-history-snapshot",
        "file-history-delta",
        "bridge-session",
    }
)
MAX_OBSERVATION_BYTES = 16 * 1024 * 1024
MAX_OBSERVATION_RECORDS = 4096
UNQUALIFIED_CAPABILITIES = ObserverCapabilities()


class _Shape(Exception):
    pass


def mapping(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise _Shape("non_object_field")
    return value


def timestamp(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.timestamp() if parsed.tzinfo is not None else None
    except ValueError, OverflowError:
        return None


@dataclass
class _Group:
    message_id: str
    texts: list[str] = field(default_factory=list)
    evidence: list[SourceEvidence] = field(default_factory=list)
    final_uuid: str | None = None
    terminal_text: bool = False


def observe_reply(
    request: ObserveRequest,
    records: tuple[MessageRecord, ...],
    *,
    completion: CompletionProof | None = None,
    capabilities: ObserverCapabilities = UNQUALIFIED_CAPABILITIES,
) -> ReplyObservation:
    """Inputs come from selected-source ports; this function does no I/O.

    capabilities/completion are trusted composition/verification-port inputs,
    not fields that future MCP callers may supply. The default enables no
    unvalidated native completion method or tool-result profile.
    """
    root_evidence: SourceEvidence | None = None
    peer: PeerLabels | None = None

    def result(state: S, reason: str, reply: ObservedReply | None = None) -> ReplyObservation:
        return ReplyObservation(
            request.request_id, state, reason, root_evidence, peer, reply, reply is not None
        )

    if (
        len(records) > MAX_OBSERVATION_RECORDS
        or sum(len(r.raw) for r in records) > MAX_OBSERVATION_BYTES
    ):
        return result(S.REPLY_PENDING, "observation_limit")
    parsed: list[tuple[dict[str, object], SourceEvidence]] = []
    incomplete = False
    expected_offset = request.anchor.after_byte
    try:
        for index, record_input in enumerate(records):
            evidence = record_input.evidence
            if (evidence.source_id, evidence.generation) != (
                request.anchor.source_id,
                request.anchor.generation,
            ):
                return result(S.INTERRUPTED_UNKNOWN, "source_generation_changed")
            if evidence.span.start != expected_offset:
                return result(S.SCHEMA_MISMATCH, "source_gap")
            expected_offset = evidence.span.end
            if (
                evidence.span.end - evidence.span.start != len(record_input.raw)
                or hashlib.sha256(record_input.raw).hexdigest() != evidence.sha256
            ):
                return result(S.SCHEMA_MISMATCH, "record_evidence_mismatch")
            if len(record_input.raw) > MAX_RECORD_BYTES:
                return result(S.SCHEMA_MISMATCH, "record_too_large")
            if not record_input.raw.endswith(b"\n"):
                if index != len(records) - 1:
                    return result(S.SCHEMA_MISMATCH, "incomplete_middle_record")
                incomplete = True
                break
            data = strict_json(record_input.raw)
            if not isinstance(data.get("type"), str):
                raise _Shape("record_type_shape")
            for key in ("origin", "message", "attachment"):
                if key in data:
                    mapping(data[key])
            attachment = mapping(data.get("attachment", {}))
            if "origin" in attachment:
                mapping(attachment["origin"])
            if "isSidechain" in data and type(data["isSidechain"]) is not bool:
                raise _Shape("sidechain_field_shape")
            for key in ("parentUuid", "logicalParentUuid"):
                value = data.get(key)
                if value is not None and (not isinstance(value, str) or not native_uuid(value)):
                    raise _Shape("parent_field_shape")
            if "message" in data:
                msg = mapping(data["message"])
                if not isinstance(msg.get("role"), str) or not isinstance(
                    msg.get("content"), (str, list)
                ):
                    raise _Shape("message_field_shape")
                if isinstance(msg["content"], list):
                    for block in msg["content"]:
                        mapping(block)
            parsed.append((data, evidence))
    except _Shape as error:
        return result(S.SCHEMA_MISMATCH, str(error))
    except ValueError, TypeError, RecursionError, OverflowError:
        return result(S.SCHEMA_MISMATCH, "malformed_record")

    candidates = []
    seen_uuids: set[str] = set()
    for index, (record, _) in enumerate(parsed):
        origin = mapping(record.get("origin", {}))
        attachment = mapping(record.get("attachment", {}))
        if (
            attachment.get("type") == "queued_command"
            and mapping(attachment.get("origin", {})).get("msg_id") == request.message_id
        ):
            return result(S.COMPLETION_UNCONFIRMED, "peer_message_queued_unverified")
        uid = record.get("uuid")
        if uid is not None:
            if not isinstance(uid, str) or not native_uuid(uid):
                return result(S.SCHEMA_MISMATCH, "record_uuid_shape")
            if uid in seen_uuids:
                return result(S.SCHEMA_MISMATCH, "duplicate_record_uuid")
            seen_uuids.add(uid)
        if uid == request.message_id or origin.get("msg_id") == request.message_id:
            candidates.append(index)
    if len(candidates) > 1:
        return result(S.SCHEMA_MISMATCH, "root_ambiguous")
    if not candidates:
        return result(S.WRITE_UNCONFIRMED, "peer_root_not_observed")
    root_index = candidates[0]
    root, candidate_evidence = parsed[root_index]
    origin = mapping(root.get("origin", {}))
    message = mapping(root.get("message", {}))
    if (
        root.get("type") != "user"
        or message.get("role") != "user"
        or root.get("uuid") != request.message_id
        or root.get("sessionId") != request.receiver.native_session_id
        or origin.get("kind") != "peer"
        or origin.get("msg_id") != request.message_id
    ):
        return result(S.SCHEMA_MISMATCH, "root_identity_mismatch")
    if not isinstance(origin.get("body"), str) or origin["body"] != request.expected_body:
        return result(S.SCHEMA_MISMATCH, "root_body_mismatch")
    self_sent, sender_label = origin.get("selfSent"), origin.get("from")
    if type(self_sent) is not bool or not isinstance(sender_label, str) or len(sender_label) > 512:
        return result(S.SCHEMA_MISMATCH, "peer_label_shape")
    root_evidence = candidate_evidence
    try:
        sender_label.encode("utf-8", errors="strict")
    except UnicodeError:
        return result(S.SCHEMA_MISMATCH, "peer_label_shape")
    peer = PeerLabels(self_sent, sender_label)
    if root.get("isSidechain") is True:
        return result(S.SIDECHAIN_UNKNOWN, "peer_root_on_sidechain")
    for record, _ in parsed[:root_index]:
        if "message" in record:
            return result(S.INTERRUPTED_UNKNOWN, "activity_before_peer_root")
        if (
            record.get("type") not in METADATA
            or "uuid" in record
            or "origin" in record
            or "attachment" in record
        ):
            return result(S.SCHEMA_MISMATCH, "unqualified_record_before_root")

    descendants = {request.message_id}
    groups: dict[str, _Group] = {}
    last_message_id: str | None = None
    pending_tools: dict[str, str] = {}
    used_tools: set[str] = set()
    tool_flow = False
    blocked = False
    latest_timestamp = timestamp(root.get("timestamp"))
    timestamps_complete = latest_timestamp is not None
    stop_summaries: set[SourceEvidence] = set()
    latest_message_end = candidate_evidence.span.end
    try:
        for record, evidence in parsed[root_index + 1 :]:
            kind = record.get("type")
            if kind in METADATA and not any(
                k in record for k in ("uuid", "message", "origin", "attachment")
            ):
                continue
            if (
                record.get("isCompactSummary") is True
                or kind == "system"
                and record.get("subtype") == "compact_boundary"
            ):
                return result(S.COMPACTED_UNKNOWN, "compaction_boundary")
            if record.get("isSidechain") is True:
                return result(S.SIDECHAIN_UNKNOWN, "sidechain_record")
            if record.get("sessionId") != request.receiver.native_session_id:
                return result(S.INTERRUPTED_UNKNOWN, "native_session_changed")
            uid = record.get("uuid")
            parent = record.get("parentUuid")
            if not isinstance(uid, str) or parent not in descendants:
                return result(S.SCHEMA_MISMATCH, "unresolved_parent")
            if record.get("logicalParentUuid", parent) not in descendants:
                return result(S.SCHEMA_MISMATCH, "unresolved_logical_parent")
            descendants.add(uid)
            moment = timestamp(record.get("timestamp"))
            if moment is None:
                timestamps_complete = False
            else:
                latest_timestamp = max(latest_timestamp or moment, moment)
            if kind == "system" and record.get("subtype") == "stop_hook_summary":
                stop_summaries.add(evidence)
                if record.get("preventContinuation") is True:
                    blocked = True
                elif (
                    "preventContinuation" in record
                    and type(record["preventContinuation"]) is not bool
                ):
                    raise _Shape("stop_summary_shape")
                # The name/flag alone never certifies completion.
                continue
            if kind == "system":
                return result(S.COMPLETION_UNCONFIRMED, "system_event_unverified")
            if kind == "attachment":
                return result(S.COMPLETION_UNCONFIRMED, "attachment_semantics_unverified")
            message = mapping(record.get("message", {}))
            if message.get("role") != kind or kind not in ("user", "assistant"):
                raise _Shape("message_role_shape")
            latest_message_end = evidence.span.end
            content = message.get("content")
            blocks: list[dict[str, object]]
            if isinstance(content, str):
                blocks = [{"type": "text", "text": content}]
            elif isinstance(content, list):
                blocks = [mapping(value) for value in content]
            else:
                raise _Shape("content_shape")
            if kind == "user":
                # Matching IDs are necessary but not sufficient qualification.
                # Until a native tool-flow sample qualifies this shape, keep it pending.
                if any(key in record for key in ("origin", "promptSource", "turnOrigin")):
                    return result(S.INTERRUPTED_UNKNOWN, "user_provenance_unqualified")
                if not blocks or any(block.get("type") != "tool_result" for block in blocks):
                    return result(S.INTERRUPTED_UNKNOWN, "user_message_unclassified")
                for block in blocks:
                    call_id = block.get("tool_use_id")
                    if not isinstance(call_id, str) or call_id not in pending_tools:
                        raise _Shape("tool_result_correlation")
                    if "is_error" in block and type(block["is_error"]) is not bool:
                        raise _Shape("tool_result_error_shape")
                    if not isinstance(block.get("content"), (str, list)):
                        raise _Shape("tool_result_content_shape")
                    result_content = block.get("content")
                    if isinstance(result_content, list):
                        for value in result_content:
                            part = mapping(value)
                            if part.get("type") != "text" or not isinstance(part.get("text"), str):
                                return result(
                                    S.COMPLETION_UNCONFIRMED, "tool_result_content_unverified"
                                )
                    del pending_tools[call_id]
                tool_flow = True
                continue
            message_id = message.get("id")
            if not isinstance(message_id, str) or not identifier(message_id):
                raise _Shape("assistant_message_id_shape")
            last_message_id = message_id
            group = groups.setdefault(message_id, _Group(message_id))
            texts = []
            calls = False
            for block in blocks:
                block_type = block.get("type")
                if block_type == "text":
                    text = block.get("text")
                    if not isinstance(text, str):
                        raise _Shape("text_block_shape")
                    text.encode("utf-8", errors="strict")
                    texts.append(text)
                elif block_type in ("thinking", "redacted_thinking"):
                    continue
                elif block_type == "tool_use":
                    call_id, name = block.get("id"), block.get("name")
                    if (
                        not isinstance(call_id, str)
                        or not identifier(call_id)
                        or call_id in used_tools
                        or not isinstance(name, str)
                        or not identifier(name)
                        or not isinstance(block.get("input"), dict)
                    ):
                        raise _Shape("tool_use_shape")
                    pending_tools[call_id] = name
                    used_tools.add(call_id)
                    calls = tool_flow = True
                else:
                    return result(S.COMPLETION_UNCONFIRMED, "content_block_unverified")
            stop = message.get("stop_reason")
            if stop in ("max_tokens", "pause_turn"):
                return result(S.LENGTH_LIMITED_UNKNOWN, "non_final_stop_reason")
            if stop not in (None, "end_turn", "stop_sequence", "tool_use"):
                return result(S.COMPLETION_UNCONFIRMED, "stop_reason_unverified")
            if texts or calls:
                blocked = False
                group.terminal_text = (
                    any(texts) and stop in ("end_turn", "stop_sequence") and not calls
                )
            if texts:
                group.texts.extend(texts)
                group.evidence.append(evidence)
                group.final_uuid = uid
    except _Shape as error:
        return result(S.SCHEMA_MISMATCH, str(error))
    except TypeError, ValueError, RecursionError:
        return result(S.SCHEMA_MISMATCH, "message_field_shape")

    if incomplete:
        return result(S.REPLY_PENDING, "incomplete_tail")
    if pending_tools:
        return result(S.REPLY_PENDING, "tool_results_pending")
    if tool_flow and not capabilities.tool_results:
        return result(S.COMPLETION_UNCONFIRMED, "tool_flow_unverified")
    candidate = groups.get(last_message_id or "")
    if candidate is None or not candidate.terminal_text or not candidate.final_uuid:
        return result(S.REPLY_PENDING, "no_final_text_candidate")
    if blocked:
        return result(S.COMPLETION_UNCONFIRMED, "stop_blocked")
    if completion is None:
        return result(S.COMPLETION_UNCONFIRMED, "native_completion_missing")
    if completion.method not in capabilities.completion_methods:
        return result(S.COMPLETION_UNCONFIRMED, "completion_method_unverified")
    if (
        completion.request_id != request.request_id
        or completion.root_uuid != request.message_id
        or completion.final_record_uuid != candidate.final_uuid
        or completion.receiver != request.receiver
        or completion.anchor != request.anchor
        or completion.observed_through != expected_offset
    ):
        return result(S.COMPLETION_UNCONFIRMED, "completion_proof_mismatch")
    if completion.method == CompletionMethod.STOP_SUMMARY and (
        completion.evidence not in stop_summaries
        or completion.evidence.span.start < latest_message_end
    ):
        return result(S.COMPLETION_UNCONFIRMED, "completion_proof_mismatch")
    if completion.method == CompletionMethod.REGISTRY_IDLE and (
        not timestamps_complete
        or latest_timestamp is None
        or completion.state_updated_at is None
        or not latest_timestamp <= completion.state_updated_at <= completion.observed_at
    ):
        return result(S.COMPLETION_UNCONFIRMED, "idle_state_not_fresh")
    reply = ObservedReply(
        request.request_id,
        candidate.message_id,
        "".join(candidate.texts),
        tuple(candidate.evidence),
        completion,
    )
    return result(S.REPLY_RECEIVED, "native_completion_verified", reply)
