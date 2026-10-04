"""Conservative ordinary-context projection over an immutable native snapshot."""

import hashlib
import json
from dataclasses import asdict

from agent_context_hub.domain.archive import (
    ArchiveGap,
    Projection,
    RecordInfo,
    SnapshotManifest,
    branch_records,
)
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.models import ByteRange, NativeIdentity, ObjectRef, RecordKind
from agent_context_hub.domain.sync import Anchor, SourceView, WorkItem

from .records import obj, strict_json


def encoded(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode(
        "utf-8"
    )


def reference(raw: bytes) -> ObjectRef:
    return ObjectRef(hashlib.sha256(raw).hexdigest(), len(raw))


def origin(manifest: SnapshotManifest, record: RecordInfo, pointer: str) -> str:
    # Identical bytes at different positions are independent records. Snapshot IDs are not identity.
    return hashlib.sha256(
        encoded(
            (
                manifest.source_key,
                manifest.source_generation,
                record.position.start,
                record.sha256,
                record.native_session_id,
                pointer,
            )
        )
    ).hexdigest()


def at(value: object, pointer: str) -> object:
    for part in pointer.split("/")[1:]:
        key = part.replace("~1", "/").replace("~0", "~")
        if isinstance(value, dict):
            value = value[key]
        elif isinstance(value, list):
            value = value[int(key)]
        else:
            raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
    return value


def read_lines(raw: str, start: int = 1) -> str:
    return "\n".join(f"{n}\t{line}" for n, line in enumerate(raw.splitlines(), start))


def multimodal_field(value: object) -> bool:
    if isinstance(value, dict):
        if value.get("type") in ("image", "input_image", "document"):
            return True
        if value.get("type") == "tool_result":
            return multimodal_field(value.get("content"))
    if isinstance(value, list):
        return any(multimodal_field(block) for block in value)
    return False


def resolved_execution_result(
    value: dict[str, object], calls: dict[str, dict[str, object]]
) -> bool:
    """The user-message tool_result is delivery content; the sibling is archive-only.

    This is structural classification, not equality-based deduplication. Missing or
    ambiguous model-message results remain unresolved, regardless of the sibling's value.
    """
    message = obj(value.get("message"))
    blocks = message.get("content")
    if (
        "toolUseResult" not in value
        or value.get("type") != "user"
        or message.get("role") != "user"
        or not isinstance(blocks, list)
    ):
        return False
    results = [obj(b) for b in blocks if obj(b).get("type") == "tool_result"]
    if not results:
        return False
    seen = set()
    for result in results:
        key = result.get("tool_use_id")
        if not isinstance(key, str) or not key or key not in calls or key in seen:
            return False
        seen.add(key)
        # The Messages API permits an empty result with no content member.
        content = result.get("content", "")
        if not isinstance(content, (str, list)):
            return False
        if isinstance(content, list) and any(
            obj(b).get("type") not in ("text", "image", "document")
            or obj(b).get("type") == "text"
            and not isinstance(obj(b).get("text"), str)
            for b in content
        ):
            return False
        if "is_error" in result and type(result["is_error"]) is not bool:
            return False
    return True


class ContextCodec:
    def render(
        self,
        manifest: SnapshotManifest,
        projection: Projection,
        records: tuple[tuple[RecordInfo, bytes], ...],
        branch: str,
        copies: frozenset[str],
        controls: frozenset[str] = frozenset(),
        bridge_controls: frozenset[str] = frozenset(),
        read_copies: frozenset[str] = frozenset(),
    ) -> tuple[SourceView, tuple[bytes, ...]]:
        # The archive keeps an unfinished tail, but sync/branch anchors stop at complete records.
        selected = tuple(
            record
            for record in branch_records(projection, branch)
            if record.position.end <= manifest.evidence.complete_end
        )
        selected_ordinals = {r.ordinal for r in selected}
        selected_by_ordinal = {r.ordinal: r for r in selected}
        values = {}
        invalid_records = set()
        for record, raw in records:
            if record.ordinal not in selected_ordinals:
                continue
            try:
                values[record.ordinal] = strict_json(raw)
            except ValueError, RecursionError:
                values[record.ordinal] = {}
                invalid_records.add(record.ordinal)
        calls: dict[str, dict[str, object]] = {}
        duplicated: set[str] = set()
        for value in values.values():
            message = obj(value.get("message"))
            if value.get("type") != "assistant" or message.get("role") != "assistant":
                continue
            blocks = message.get("content")
            for block in blocks if isinstance(blocks, list) else []:
                block = obj(block)
                if block.get("type") == "tool_use" and isinstance(block.get("id"), str):
                    key = str(block["id"])
                    if key in calls:
                        duplicated.add(key)
                    calls[key] = block
        for key in duplicated:
            calls.pop(key, None)
        items = []
        bodies = []
        excluded = []
        blockers: list[ArchiveGap] = []
        resolved: set[tuple[int, str]] = set()
        for record in selected:
            if record.ordinal in invalid_records:
                blockers.append(
                    ArchiveGap(
                        "invalid_record", record.position.start, record.position.end, record.ordinal
                    )
                )
                continue
            value = values[record.ordinal]
            shadow = resolved_execution_result(value, calls)
            if shadow:
                resolved.add((record.ordinal, "tool_result_representation_unresolved"))
            for part in record.parts:
                key = origin(manifest, record, part.pointer)
                if key in bridge_controls:
                    excluded.append((record.ordinal, part.pointer, "verified_bridge_control"))
                    continue
                if key in controls:
                    excluded.append((record.ordinal, part.pointer, "verified_identity_control"))
                    continue
                if key in copies:
                    excluded.append(
                        (
                            record.ordinal,
                            part.pointer,
                            "verified_read_copy" if key in read_copies else "verified_transfer",
                        )
                    )
                    continue
                if part.pointer == "/toolUseResult" and shadow:
                    excluded.append((record.ordinal, part.pointer, "execution_result_archive_only"))
                    continue
                if part.kind in (
                    RecordKind.THINKING,
                    RecordKind.CONFIGURATION,
                    RecordKind.COMPACTION,
                    RecordKind.BLOCKED_INPUT,
                    RecordKind.METADATA,
                ):
                    excluded.append((record.ordinal, part.pointer, part.kind.value))
                    continue
                if part.kind == RecordKind.UNKNOWN:
                    blockers.append(
                        ArchiveGap(
                            "unsupported_record_semantics",
                            record.position.start,
                            record.position.end,
                            record.ordinal,
                        )
                    )
                    continue
                raw_part = at(value, part.pointer)
                if part.kind != RecordKind.TOOL_CALL and multimodal_field(raw_part):
                    blockers.append(
                        ArchiveGap(
                            "multimodal_delivery_unverified",
                            record.position.start,
                            record.position.end,
                            record.ordinal,
                        )
                    )
                    continue
                # Keep native field values; they remain history, not executable commands.
                try:
                    body = (
                        raw_part.encode("utf-8") if isinstance(raw_part, str) else encoded(raw_part)
                    )
                except UnicodeEncodeError:
                    blockers.append(
                        ArchiveGap(
                            "non_utf8_ordinary_value",
                            record.position.start,
                            record.position.end,
                            record.ordinal,
                        )
                    )
                    continue
                items.append(
                    WorkItem(
                        key,
                        manifest.snapshot_id,
                        record.ordinal,
                        part.pointer,
                        part.kind.value,
                        reference(body),
                        record.position,
                    )
                )
                bodies.append(body)
        for gap in manifest.gaps:
            if not gap.blocking or gap.record is not None and gap.record not in selected_ordinals:
                continue
            if (gap.record, gap.code) in resolved:
                continue
            # Explicit selection defines scope, not proof of runtime activity.
            if gap.code == "active_branch_unknown" and branch != "all":
                continue
            if gap.record is not None:
                located = selected_by_ordinal[gap.record]
                blockers.append(
                    ArchiveGap(gap.code, located.position.start, located.position.end, gap.record)
                )
            else:
                blockers.append(gap)
        for dependency in manifest.dependencies:
            if dependency.source.record in selected_ordinals:
                located = selected_by_ordinal[dependency.source.record]
                blockers.append(
                    ArchiveGap(
                        "external_dependency_delivery_unverified",
                        located.position.start,
                        located.position.end,
                        located.ordinal,
                    )
                )
        return SourceView(
            manifest.source_key,
            manifest.snapshot_id,
            manifest.source_generation,
            manifest.source.identity,
            manifest.source.project,
            manifest.source.title,
            branch,
            tuple(Anchor(r.ordinal, r.sha256) for r in selected),
            tuple(items),
            tuple(excluded),
            tuple(sorted({gap.code for gap in blockers})),
            manifest.evidence.complete_end,
            tuple(dict.fromkeys(blockers)),
        ), tuple(bodies)

    def body(
        self, items: tuple[tuple[str, str, bytes], ...]
    ) -> tuple[bytes, tuple[ByteRange, ...]]:
        output = bytearray()
        spans = []
        for key, kind, raw in items:
            if output:
                output.extend(b"\n")
            start = len(output)
            output.extend(
                encoded({"origin": key, "kind": kind, "text": raw.decode("utf-8", errors="strict")})
            )
            spans.append(ByteRange(start, len(output)))
        return bytes(output), tuple(spans)

    def split(
        self, body: bytes, delivery_id: str, target: NativeIdentity
    ) -> tuple[tuple[ByteRange, bytes], ...]:
        # Conservative wire budgets, including JSON escaping and the envelope header.
        # These are not measured universal tool limits or a context-window estimate.
        limits = {"claude": 4096, "codex": 8192}
        if target.endpoint not in limits:
            raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
        limit = limits[target.endpoint]
        text = body.decode("utf-8", errors="strict")
        result = []
        start = 0
        position = 0
        while position < len(text):
            low, high = position + 1, min(position + limit, len(text))
            best = position
            while low <= high:
                middle = (low + high) // 2
                raw = text[position:middle].encode("utf-8")
                envelope = self.envelope(
                    delivery_id,
                    asdict(target),
                    ByteRange(start, start + len(raw)),
                    reference(raw),
                    raw,
                )
                if len(envelope) <= limit:
                    best, low = middle, middle + 1
                else:
                    high = middle - 1
            if best == position:
                raise HubError(ErrorCode.INVALID_INPUT)
            raw = text[position:best].encode("utf-8")
            result.append((ByteRange(start, start + len(raw)), raw))
            position, start = best, start + len(raw)
        return tuple(result)

    def envelope(
        self, delivery_id: str, target: object, span: ByteRange, ref: ObjectRef, body: bytes
    ) -> bytes:
        return encoded(
            {
                "format": "ach.delivery/1",
                "delivery_id": delivery_id,
                "target": target,
                "start": span.start,
                "end": span.end,
                "sha256": ref.sha256,
                "history": body.decode("utf-8", errors="strict"),
            }
        )
