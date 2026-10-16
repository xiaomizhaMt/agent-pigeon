"""Canonical task identity, native frame and qualified observation policy."""

import hashlib
import json
from dataclasses import asdict
from datetime import datetime

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.message_tasks import DispatchInput, FrozenMessage, MessageTask
from agent_context_hub.domain.messaging import (
    MAX_FRAME_BYTES,
    MAX_REPLY_PAGE_BYTES,
    CompletionMethod,
    CompletionProof,
    MessageRecord,
    ObserverCapabilities,
    ObserveRequest,
    ReplyCursor,
    ReplyObservation,
    ReplyPage,
)

from .claude_messages import observe_reply
from .message_envelope import ContextReference, SenderDescription, render_envelope, reply_page
from .records import strict_json


def canonical(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


class MessageTaskCodec:
    def __init__(self, capabilities: ObserverCapabilities | None = None) -> None:
        # Deployment must not promote synthetic completion profiles to native compatibility.
        self.capabilities = capabilities or ObserverCapabilities()

    @property
    def requires_idle_proof(self) -> bool:
        return CompletionMethod.REGISTRY_IDLE in self.capabilities.completion_methods

    def fingerprint(self, value: DispatchInput) -> str:
        return hashlib.sha256(canonical(asdict(value))).hexdigest()

    def freeze(self, task: MessageTask, round_number: int) -> FrozenMessage:
        peer = task.sender
        sender = SenderDescription(
            task.receipt.caller,
            peer.title or "（未命名）",
            peer.project_id,
            peer.project.name or "无文件夹",
        )
        envelope = render_envelope(
            sender,
            task.receipt.request_id,
            round_number,
            task.input.task_body,
            tuple(
                ContextReference(r.kind, r.reference_id, r.start, r.length)
                for r in task.input.context_refs
            ),
        )
        msg_id = task.receipt.native_message_id
        frame = (
            canonical(
                {
                    "msgV": 1,
                    "msg_id": msg_id,
                    "uuid": msg_id,
                    "type": "user",
                    "message": {"role": "user", "content": envelope.wire_content},
                    "priority": "next",
                }
            )
            + b"\n"
        )
        if len(frame) > MAX_FRAME_BYTES:
            raise HubError(ErrorCode.MESSAGE_TOO_LARGE)
        return FrozenMessage(
            envelope.canonical_body, envelope.canonical_body_sha256, frame.decode("utf-8")
        )

    def observe(
        self,
        task: MessageTask,
        records: tuple[MessageRecord, ...],
        now: float,
        completion: CompletionProof | None = None,
    ) -> ReplyObservation:
        if task.source is None or task.frozen is None:
            raise HubError(ErrorCode.EVIDENCE_UNAVAILABLE)
        request = ObserveRequest(
            task.receipt.request_id,
            task.receipt.native_message_id,
            task.receipt.receiver,
            task.source.anchor,
            task.frozen.body,
        )
        proof = completion
        if CompletionMethod.STOP_SUMMARY in self.capabilities.completion_methods and records:
            try:
                rows = [(strict_json(r.raw), r.evidence) for r in records]
                endings = [
                    (r, e)
                    for r, e in rows
                    if r.get("type") == "system"
                    and r.get("subtype") == "stop_hook_summary"
                    and r.get("preventedContinuation") is False
                ]
                texts = [r for r, _ in rows if r.get("type") == "assistant" and _has_text(r)]
                if endings and texts:
                    row, evidence = endings[-1]
                    stamp = datetime.fromisoformat(str(row.get("timestamp")))
                    if stamp.tzinfo is not None and stamp.timestamp() <= now:
                        proof = CompletionProof(
                            request.request_id,
                            request.message_id,
                            str(texts[-1].get("uuid")),
                            request.receiver,
                            request.anchor,
                            records[-1].evidence.span.end,
                            CompletionMethod.STOP_SUMMARY,
                            evidence,
                            now,
                        )
            except ValueError, TypeError, KeyError, HubError, RecursionError:
                proof = None
        return observe_reply(request, records, completion=proof, capabilities=self.capabilities)

    def page(
        self, task: MessageTask, cursor: ReplyCursor | None, limit: int = MAX_REPLY_PAGE_BYTES
    ) -> ReplyPage:
        if task.observation is None or task.observation.reply is None:
            raise HubError(ErrorCode.MESSAGE_PENDING)
        return reply_page(task.observation.reply, cursor, limit=limit)


def _has_text(row: dict[str, object]) -> bool:
    message = row.get("message")
    if not isinstance(message, dict):
        return False
    content = message.get("content")
    return (
        bool(content)
        if isinstance(content, str)
        else isinstance(content, list)
        and any(
            isinstance(b, dict)
            and b.get("type") == "text"
            and isinstance(b.get("text"), str)
            and b["text"]
            for b in content
        )
    )
