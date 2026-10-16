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
from agent_context_hub.adapters.message_tasks import _has_text, canonical
from agent_context_hub.adapters.records import strict_json
from agent_context_hub.application.peer_ports import PeerMetadata
from agent_context_hub.domain.errors import ErrorCode as E
from agent_context_hub.domain.errors import HubError
from agent_context_hub.domain.message_tasks import MessageSource, MessageTask
from agent_context_hub.domain.messaging import (
    CompletionMethod,
    CompletionProof,
    MessageRecord,
    ReplyAnchor,
    SourceEvidence,
)
from agent_context_hub.domain.messaging_peers import ReceiverSnapshot
from agent_context_hub.domain.models import ByteRange, ObjectRef
from agent_context_hub.infrastructure.storage.objects import FileObjects

from .claude_peer import checked_path
from .json_fields import JsonFields
from .windows_process import process_info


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

    def _idle_projection(
        self, task: MessageTask, records: tuple[MessageRecord, ...], now: float
    ) -> tuple[bytes, str, float] | None:
        if not records or task.source is None:
            return None
        runtime = task.receiver.runtime
        try:
            cli, desktop = process_info(runtime.cli_pid), process_info(runtime.desktop_pid)
            if cli.name != "claude.exe" or desktop.name != "claude.exe":
                return None
            if (cli.started_at, desktop.started_at, cli.version, desktop.version) != (
                runtime.cli_started_at,
                runtime.desktop_started_at,
                *runtime.versions[1:],
            ):
                return None
            path = checked_path(self.home / ".claude/sessions" / f"{runtime.cli_pid}.json")
            with path.open("rb") as stream:
                raw = stream.read(65537)
            if len(raw) > 65536:
                return None
            row = JsonFields(raw.decode("utf-8")).root
            if (
                row.get("pid"),
                row.get("sessionId"),
                row.get("hostSessionId"),
                row.get("version"),
                row.get("status"),
            ) != (
                runtime.cli_pid,
                task.receiver.peer.native_id,
                task.receiver.peer.actor_id,
                runtime.versions[0],
                "idle",
            ):
                return None
            stamp = row.get("statusUpdatedAt")
            if (
                type(stamp) not in (int, float)
                or not isinstance(stamp, (int, float))
                or not 0 < stamp / 1000 <= now
            ):
                return None
            source_state = file_generation(Path(task.source.locator))
            if (
                source_state[0] != task.source.anchor.generation
                or source_state[1] != records[-1].evidence.span.end
            ):
                return None  # Never certify an old end_turn when newer log records were not read.
            texts = [
                r
                for entry in records
                if (r := strict_json(entry.raw)).get("type") == "assistant" and _has_text(r)
            ]
            if not texts or not isinstance(texts[-1].get("uuid"), str):
                return None
            public = {
                "format": "ach.registry-projection/1",
                "pid": runtime.cli_pid,
                "session_id": task.receiver.peer.native_id,
                "desktop_id": task.receiver.peer.actor_id,
                "cli_started_at": runtime.cli_started_at,
                "desktop_started_at": runtime.desktop_started_at,
                "versions": runtime.versions,
                "status": "idle",
                "status_updated_at": stamp / 1000,
            }
            return canonical(public), str(texts[-1]["uuid"]), stamp / 1000
        except OSError, ValueError, TypeError, HubError, RecursionError:
            return None

    async def completion(
        self, task: MessageTask, records: tuple[MessageRecord, ...], now: float
    ) -> CompletionProof | None:
        await self._identity(task.receiver)
        projected = await asyncio.to_thread(self._idle_projection, task, records, now)
        if projected is None or task.source is None:
            return None
        raw, final_uuid, updated = projected
        reference = await self.objects.put(
            raw
        )  # Only whitelist fields, never native socket/token bytes.
        evidence = SourceEvidence(
            "object:" + reference.sha256,
            "registry-projection/1",
            ByteRange(0, reference.size),
            reference.sha256,
        )
        return CompletionProof(
            task.receipt.request_id,
            task.receipt.native_message_id,
            final_uuid,
            task.receipt.receiver,
            task.source.anchor,
            records[-1].evidence.span.end,
            CompletionMethod.REGISTRY_IDLE,
            evidence,
            now,
            updated,
        )

    async def preserve(self, records: tuple[MessageRecord, ...]) -> ObjectRef:
        return await self.objects.put(b"".join(r.raw for r in records))

    async def verify(self, evidence: ObjectRef) -> None:
        await self.objects.read(evidence)
