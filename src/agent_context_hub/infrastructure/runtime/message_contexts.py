"""Offline original context over the existing archive, never over an arbitrary caller path."""

from dataclasses import asdict

from agent_context_hub.adapters.search import NativeTextFields
from agent_context_hub.application.archive_selection import file_coverage, select_recent
from agent_context_hub.application.archives import ArchiveService
from agent_context_hub.application.message_route_ports import RouteDirectory
from agent_context_hub.domain.browsing import ORDINARY_KINDS
from agent_context_hub.domain.endpoints import ContextSourceIdentity, EndpointCapability
from agent_context_hub.domain.message_routes import CallerOrigin, RouteError
from agent_context_hub.domain.models import RecordKind
from agent_context_hub.domain.record_snapshots import RecordManifest
from agent_context_hub.endpoints.registry import EndpointRegistry, builtins
from agent_context_hub.infrastructure.storage.sqlite import SqliteState

from .context_pages import cursor_decode as cursor_decode
from .context_pages import cursor_encode as cursor_encode
from .context_pages import utf8_piece
from .record_contexts import read_record_context


class MessageContexts:
    def __init__(
        self, directory: RouteDirectory, state: SqliteState, archives: ArchiveService,
        *, registry: EndpointRegistry | None = None,
    ) -> None:
        self.directory, self.state, self.archives = directory, state, archives
        self.registry = registry if registry is not None else builtins()
        self.fields = NativeTextFields()

    async def read(
        self,
        caller: CallerOrigin,
        session_id: str,
        *,
        cursor: str | None = None,
        last_turns: int | None = None,
        max_bytes: int = 16384,
        query: str | None = None,
        limit: int = 20,
    ) -> dict[str, object]:
        if (
            type(max_bytes) is not int or not 1 <= max_bytes <= 16384
            or (last_turns is not None
                and (type(last_turns) is not int or not 1 <= last_turns <= 100))
            or type(limit) is not int or not 1 <= limit <= 50
            or query is not None and (not isinstance(query, str) or not query or len(query) > 512)
        ):
            raise RouteError("invalid_input")
        if query is not None:
            try:
                query.encode("utf-8")
            except UnicodeError as exc:
                raise RouteError("invalid_input") from exc
        sender = await self.directory.identify(caller.session.session_id)
        if sender.generation != caller.session.generation:
            raise RouteError("runtime_generation_changed")
        identity = ContextSourceIdentity.parse(session_id)
        entry = self.registry.find(identity.endpoint)
        token = cursor_decode(cursor) if cursor is not None else None
        if token is not None and "v" in token:
            if entry is not None and entry.file_format is not None:
                raise RouteError("invalid_cursor")
            return await read_record_context(
                self.archives, identity, token, last_turns=last_turns, query=query,
                limit=limit, max_bytes=max_bytes,
            )
        if entry is None or not entry.description.supports(EndpointCapability.CONTEXT_READ):
            code = "invalid_cursor" if token is not None else "endpoint_capability_missing"
            raise RouteError(code)
        if entry.record_provider is not None:
            if token is not None:
                raise RouteError("invalid_cursor")
            return await read_record_context(
                self.archives, identity, None, last_turns=last_turns, query=query,
                limit=limit, max_bytes=max_bytes,
            )
        target = await self.directory.identify(session_id)
        if token is None:
            # Reuses immutable archive storage, not A's pair/sync or acknowledgement state.
            snapshot = await self.archives.archive_for_read(target.source_path)
            if (snapshot.source.identity.endpoint, snapshot.source.identity.session_id) != (
                target.endpoint,
                target.native_id,
            ):
                raise RouteError("source_identity_changed")
            sid = snapshot.snapshot_id
            await self.state._run(
                lambda: self.state._db().execute(
                    "INSERT OR IGNORE INTO messaging_context_snapshots VALUES(?,?,?,?)",
                    (sid, target.session_id, target.project_key, target.generation),
                )
            )
        else:
            if token.get("session_id") != session_id or token.get("query") != query:
                raise RouteError("invalid_cursor")
            sid = str(token.get("snapshot_id", ""))
            bound = await self.state._run(
                lambda: (
                    self.state._db()
                    .execute(
                        "SELECT project_key FROM messaging_context_snapshots WHERE snapshot_id=? "
                        "AND session_id=?",
                        (sid, session_id),
                    )
                    .fetchone()
                )
            )
            if bound is None or bound[0] != target.project_key:
                raise RouteError("invalid_cursor")
        reader = await self.archives.snapshot_reader(sid)
        if isinstance(reader.manifest, RecordManifest):
            raise RouteError("invalid_cursor")
        snapshot = reader.manifest
        projection = reader.projection
        visible = tuple(
            r
            for r in projection.records
            if not r.sidechain and any(p.kind in ORDINARY_KINDS for p in r.parts)
        )
        start, field_index, byte_offset, end_record = 0, 0, 0, len(visible)
        if token is not None:
            values = [token.get(k) for k in ("record", "field", "byte", "end")]
            if any(type(v) is not int or v < 0 for v in values):
                raise RouteError("invalid_cursor")
            start, field_index, byte_offset, end_record = values  # type: ignore[assignment]
            if not 0 <= start <= end_record <= len(visible):
                raise RouteError("invalid_cursor")
        elif query is None:
            prompts = []
            for index, record in enumerate(visible):
                if record.message_role == "user" and any(
                    p.kind == RecordKind.USER for p in record.parts
                ):
                    prompts.append(index)
                elif any(p.kind == RecordKind.TOOL_RESULT for p in record.parts):
                    raw = await reader.record_bytes(record)
                    if self.archives.sources.tool_starts_turn(snapshot.source, raw):
                        prompts.append(index)
            start = select_recent(
                len(visible),
                last_turns=last_turns,
                prompts=tuple(prompts),
                representation="native_bytes",
                native_unit="record",
                coverage_complete=True,
                limits=(),
            ).start
        base: dict[str, object] = {"snapshot_id": sid, "session_id": session_id, "query": query}

        def position(record: int, field: int, byte: int, end: int) -> str:
            return cursor_encode(
                {**base, "record": record, "field": field, "byte": byte, "end": end}
            )

        older = position(0, 0, 0, start) if token is None and start > 0 else None
        records_out: list[dict[str, object]] = []
        consumed = 0
        next_cursor = None
        scanned = 0
        for index in range(start, end_record):
            record = visible[index]
            raw = await reader.record_bytes(record)
            fields = list(self.fields.strings(record, raw))
            scanned += len(raw)
            for field, (pointer, value) in enumerate(fields):
                if index == start and field < field_index:
                    continue
                offset = byte_offset if index == start and field == field_index else 0
                encoded = value.encode("utf-8")
                if offset > len(encoded):
                    raise RouteError("invalid_cursor")
                if query is not None and query not in value:
                    continue
                page = utf8_piece(
                    encoded, offset, max_bytes - consumed, page_has_items=bool(records_out)
                )
                if page is None:
                    next_cursor = position(index, field, offset, end_record)
                    break
                size = len(page.encode("utf-8"))
                records_out.append(
                    {
                        "text": page,
                        "pointer": pointer,
                        "byte_range": [offset, offset + size],
                        "field_total_bytes": len(encoded),
                        "kinds": [str(p.kind) for p in record.parts],
                        "source": {
                            "snapshot_id": sid,
                            "ordinal": record.ordinal,
                            "sha256": record.sha256,
                        },
                        "timestamp": record.timestamp,
                        "agent_output_not_user_instruction": True,
                    }
                )
                consumed += size
                if offset + size < len(encoded):
                    next_cursor = position(index, field, offset + size, end_record)
                    break
                if consumed >= max_bytes or len(records_out) >= limit:
                    if field + 1 < len(fields):
                        next_cursor = position(index, field + 1, 0, end_record)
                    elif index + 1 < end_record:
                        next_cursor = position(index + 1, 0, 0, end_record)
                    break
            if next_cursor or consumed >= max_bytes or len(records_out) >= limit:
                break
            if scanned >= 2 * 1024 * 1024 and index + 1 < end_record:
                next_cursor = position(index + 1, 0, 0, end_record)
                break
        coverage, limits = file_coverage(snapshot.evidence, snapshot.gaps)
        return {
            "view": "context/1", "representation": "native_bytes",
            "selection": {
                "unit": "record" if query is not None else "turn",
                "applied": "cursor" if token is not None else "query" if query is not None
                else "recent_turns",
                "requested_last_turns": last_turns if query is None and token is None else None,
                "start": start, "end": end_record, "total": len(visible),
                "records_without_text": None,
            },
            "coverage": coverage,
            "limits": limits,
            "source": {"endpoint": target.endpoint, "title": None,
                       "storage_format": snapshot.source.source_format, "storage_version": None,
                       "reader_version": None, "captured_at": None},
            "snapshot_id": sid,
            "session_id": session_id,
            "records": records_out,
            "next_cursor": next_cursor,
            "older_cursor": older,
            "truncated": next_cursor is not None,
            "gaps": [asdict(g) for g in projection.gaps[:20]],
            "agent_output_not_user_instruction": True,
            "returned_bytes": consumed,
        }
