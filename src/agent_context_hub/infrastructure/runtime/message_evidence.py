"""Read only the explicitly bound native log after a frozen byte anchor."""

import asyncio
import hashlib
import json
import re
from datetime import datetime
from pathlib import Path

from agent_context_hub.adapters.claude_messages import (
    MAX_OBSERVATION_BYTES,
    MAX_OBSERVATION_RECORDS,
)
from agent_context_hub.application.peer_ports import PeerMetadata
from agent_context_hub.domain.errors import ErrorCode as E
from agent_context_hub.domain.errors import HubError
from agent_context_hub.domain.message_tasks import MessageSource, MessageTask
from agent_context_hub.domain.messaging import MessageRecord, ReplyAnchor, SourceEvidence
from agent_context_hub.domain.messaging_peers import ReceiverSnapshot
from agent_context_hub.domain.models import ByteRange, ObjectRef
from agent_context_hub.infrastructure.storage.objects import FileObjects

from .claude_peer import checked_path


def file_generation(path: Path) -> tuple[str, int, int]:
    checked_path(path)
    stat = path.stat()
    if not stat.st_ino:
        raise HubError(E.EVIDENCE_UNAVAILABLE)
    identity = f"{stat.st_dev}:{stat.st_ino}:{getattr(stat, 'st_birthtime_ns', 0)}"
    return hashlib.sha256(identity.encode()).hexdigest(), stat.st_size, stat.st_mtime_ns


def anchor_unchanged(source: MessageSource, *, exact_end: bool) -> bool:
    try:
        path = Path(source.locator)
        generation, size, _ = file_generation(path)
        if (
            generation != source.anchor.generation
            or size < source.anchor.after_byte
            or exact_end
            and size != source.anchor.after_byte
        ):
            return False
        with path.open("rb") as stream:
            stream.seek(source.guard_start)
            raw = stream.read(source.anchor.after_byte - source.guard_start)
        return hashlib.sha256(raw).hexdigest() == source.guard_sha256
    except OSError, ValueError, HubError:
        return False


def _latest_activity(raw: bytes, native_id: str) -> float | None:
    for line in reversed(raw.splitlines(keepends=True)):
        if not line.endswith(b"\n"):
            continue
        try:
            row = json.loads(line)
            if (
                not isinstance(row, dict)
                or row.get("sessionId") != native_id
                or row.get("type") not in ("user", "assistant", "system")
            ):
                continue
            stamp = datetime.fromisoformat(row["timestamp"])
            return stamp.timestamp() if stamp.tzinfo is not None else None
        except ValueError, TypeError, KeyError:
            continue
    return None


class NativeMessageEvidence:
    def __init__(self, metadata: PeerMetadata, objects: FileObjects, home: Path) -> None:
        self.metadata, self.objects, self.home = metadata, objects, home

    async def _identity(self, receiver: ReceiverSnapshot) -> None:
        current = await self.metadata.identify("claude", receiver.peer.actor_id)
        if not current.same_identity(receiver.peer):
            raise HubError(E.RUNTIME_IDENTITY_CHANGED)

    def _capture(self, receiver: ReceiverSnapshot) -> MessageSource:
        directory = receiver.peer.project.display_directory
        if directory is None:
            raise HubError(E.EVIDENCE_UNAVAILABLE)  # Do not guess a projectless transcript path.
        folder = re.sub(r"[^a-zA-Z0-9]", "-", directory)
        path = self.home / ".claude/projects" / folder / (receiver.peer.native_id + ".jsonl")
        try:
            before = file_generation(path)
            _, end, _ = before
            with path.open("rb") as stream:
                tail_start = max(0, end - 131072)
                stream.seek(tail_start)
                tail = stream.read(end - tail_start)
            if file_generation(path) != before:
                raise HubError(E.SOURCE_UNSTABLE)
            if not tail.endswith(b"\n"):
                raise HubError(E.SOURCE_UNSTABLE)
            guard = tail[-4096:]
            source_id = hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()
            return MessageSource(
                str(path),
                ReplyAnchor(source_id, before[0], end),
                end - len(guard),
                hashlib.sha256(guard).hexdigest(),
                _latest_activity(tail, receiver.peer.native_id),
            )
        except (OSError, ValueError) as exc:
            raise HubError(E.EVIDENCE_UNAVAILABLE) from exc

    async def capture(self, receiver: ReceiverSnapshot) -> MessageSource:
        await self._identity(receiver)
        return await asyncio.to_thread(self._capture, receiver)

    async def unchanged(self, source: MessageSource, receiver: ReceiverSnapshot) -> bool:
        await self._identity(receiver)
        return await asyncio.to_thread(lambda: anchor_unchanged(source, exact_end=True))

    def _records(self, task: MessageTask) -> tuple[MessageRecord, ...]:
        source = task.source
        if source is None or not anchor_unchanged(source, exact_end=False):
            raise HubError(E.EVIDENCE_UNAVAILABLE)
        path = Path(source.locator)
        try:
            before = file_generation(path)
            if before[1] - source.anchor.after_byte > MAX_OBSERVATION_BYTES:
                raise HubError(E.MESSAGE_TOO_LARGE)
            with path.open("rb") as stream:
                stream.seek(source.anchor.after_byte)
                raw = stream.read(MAX_OBSERVATION_BYTES + 1)
            if file_generation(path) != before:
                raise HubError(E.SOURCE_UNSTABLE)
            lines = raw.splitlines(keepends=True)
            if len(raw) > MAX_OBSERVATION_BYTES or len(lines) > MAX_OBSERVATION_RECORDS:
                raise HubError(E.MESSAGE_TOO_LARGE)
            offset, result = source.anchor.after_byte, []
            for line in lines:
                end = offset + len(line)
                evidence = SourceEvidence(
                    source.anchor.source_id,
                    source.anchor.generation,
                    ByteRange(offset, end),
                    hashlib.sha256(line).hexdigest(),
                )
                result.append(MessageRecord(evidence, line))
                offset = end
            return tuple(result)
        except OSError as exc:
            raise HubError(E.EVIDENCE_UNAVAILABLE) from exc

    async def records(self, task: MessageTask) -> tuple[MessageRecord, ...]:
        await self._identity(task.receiver)
        return await asyncio.to_thread(self._records, task)

    async def preserve(self, records: tuple[MessageRecord, ...]) -> ObjectRef:
        return await self.objects.put(b"".join(r.raw for r in records))

    async def verify(self, evidence: ObjectRef) -> None:
        await self.objects.read(evidence)
