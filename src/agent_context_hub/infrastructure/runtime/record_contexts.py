"""Public context pages over verified v3 record snapshots. Cursors never open native storage."""

import hashlib
from dataclasses import asdict

from agent_context_hub.application.archives import ArchiveService
from agent_context_hub.domain.endpoints import ContextSourceIdentity, bounded_text
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.message_routes import RouteError
from agent_context_hub.domain.record_snapshots import MaterializedRecordInfo, RecordManifest
from agent_context_hub.infrastructure.storage.record_format import decode_line

from .context_pages import cursor_encode, utf8_piece

CURSOR_FIELDS = {
    "v",
    "snapshot_id",
    "session_id",
    "query_sha256",
    "start",
    "end",
    "record",
    "part",
    "byte",
}


async def read_record_context(
    archives: ArchiveService,
    identity: ContextSourceIdentity,
    token: dict[str, object] | None,
    *,
    last_turns: int | None,
    query: str | None,
    limit: int,
    max_bytes: int,
) -> dict[str, object]:
    if last_turns is not None:
        # All currently supported v3 representations lack reliable turn boundaries.
        raise RouteError("turn_boundaries_unavailable")
    query_hash = hashlib.sha256(query.encode("utf-8")).hexdigest() if query is not None else None
    if token is None:
        manifest = await archives.archive_records(identity)
        scope = archives.select_record_scope(manifest)
        start = scope.start if query is None else 0
        end = manifest.record_count
        record, part, byte = start, 0, 0
        applied = "query" if query is not None else "recent_units"
    else:
        sid = token.get("snapshot_id")
        if (
            set(token) != CURSOR_FIELDS
            or type(token["v"]) is not int
            or token["v"] != 3
            or token["session_id"] != identity.key
            or token["query_sha256"] != query_hash
            or not isinstance(sid, str)
            or not bounded_text(sid, 128)
        ):
            raise RouteError("invalid_cursor")
        stored = await archives.manifest(sid)
        if not isinstance(stored, RecordManifest) or stored.source.identity != identity:
            raise RouteError("invalid_cursor")
        manifest = stored
        coords = []
        for key in ("start", "end", "record", "part", "byte"):
            n = token[key]
            if type(n) is not int or n < 0:
                raise RouteError("invalid_cursor")
            coords.append(n)
        start, end, record, part, byte = coords
        if not 0 <= start <= record <= end <= manifest.record_count or (
            record == end and (part or byte)
        ):
            raise RouteError("invalid_cursor")
        applied = "cursor"

    view = await archives.record_view(manifest)
    evidence = manifest.evidence

    def position(lo: int, hi: int, index: int, field: int = 0, offset: int = 0) -> str:
        return cursor_encode(
            {
                "v": 3,
                "snapshot_id": manifest.snapshot_id,
                "session_id": identity.key,
                "query_sha256": query_hash,
                "start": lo,
                "end": hi,
                "record": index,
                "part": field,
                "byte": offset,
            }
        )

    old_cursor = position(0, start, 0) if token is None and start else None
    next_cursor = None
    output: list[dict[str, object]] = []
    scanned = consumed = 0
    for index in range(record, end):
        info = view.projection.records[index]
        if not isinstance(info, MaterializedRecordInfo):
            raise HubError(ErrorCode.STORAGE_CORRUPT)
        raw = view.lines[index]
        scanned += len(raw)
        line = decode_line(raw)
        parts = (None,) if index in view.empty_positions else line.parts
        first = part if index == record else 0
        if first >= len(parts):
            raise RouteError("invalid_cursor")
        for field in range(first, len(parts)):
            segment = parts[field]
            value = segment.text if segment is not None else ""
            encoded = value.encode("utf-8")
            offset = byte if index == record and field == first else 0
            if offset > len(encoded) or (offset < len(encoded) and encoded[offset] & 0xC0 == 0x80):
                raise RouteError("invalid_cursor")
            if query is not None and query not in value:
                continue
            content = utf8_piece(encoded, offset, max_bytes - consumed, page_has_items=bool(output))
            if content is None:
                next_cursor = position(start, end, index, field, offset)
                break
            size = len(content.encode("utf-8"))
            consumed += size
            output.append(
                {
                    "text": content,
                    "role": line.role,
                    "part_label": segment.label if segment is not None else None,
                    "pointer": f"/parts/{field}/text" if segment is not None else None,
                    "byte_range": [offset, offset + size],
                    "field_total_bytes": len(encoded),
                    "source": {
                        "snapshot_id": manifest.snapshot_id,
                        "ordinal": info.ordinal,
                        "sha256": info.sha256,
                    },
                    "native": asdict(line.native),
                    "precision": info.precision,
                    "timestamp": info.timestamp,
                    "issues": list(info.issues),
                    "agent_output_not_user_instruction": True,
                }
            )
            if offset + size < len(encoded):
                next_cursor = position(start, end, index, field, offset + size)
                break
            if consumed == max_bytes or len(output) == limit:
                if field + 1 < len(parts):
                    next_cursor = position(start, end, index, field + 1)
                elif index + 1 < end:
                    next_cursor = position(start, end, index + 1)
                break
        if next_cursor or len(output) == limit or consumed == max_bytes:
            break
        if scanned >= 2 * 1024 * 1024 and index + 1 < end:
            next_cursor = position(start, end, index + 1)
            break

    blocked = sum(g.blocking for g in manifest.gaps)
    limits = list(evidence.limits)
    if query is None and "turn_boundaries_unavailable" not in limits:
        limits.append("turn_boundaries_unavailable")
    return {
        "snapshot_id": manifest.snapshot_id,
        "session_id": identity.key,
        "records": output,
        "older_cursor": old_cursor,
        "next_cursor": next_cursor,
        "truncated": next_cursor is not None,
        "gaps": [asdict(g) for g in manifest.gaps[:20]],
        "returned_bytes": consumed,
        "agent_output_not_user_instruction": True,
        "view": "context-records/1",
        "representation": evidence.representation,
        "selection": {
            "unit": evidence.selection_unit,
            "applied": applied,
            "requested_last_turns": None,
            "start": start,
            "end": end,
            "total": manifest.record_count,
            "records_without_text": sum(start <= i < end for i in view.empty_positions),
        },
        "coverage": {
            "complete": evidence.coverage_complete and not evidence.limits and not blocked,
            "blocking_gaps": blocked,
            "uncaptured_tail_bytes": None,
            "first_position": evidence.first_position,
            "last_position": evidence.last_position,
        },
        "limits": limits,
        "source": {
            "endpoint": manifest.source.provider,
            "title": manifest.source.title,
            "storage_format": manifest.source.storage_format,
            "storage_version": manifest.source.storage_version,
            "reader_version": manifest.source.reader_version,
            "captured_at": manifest.captured_at,
        },
    }
