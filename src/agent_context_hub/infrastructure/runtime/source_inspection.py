"""Count registered sources or existing snapshots without storing content or creating receipts."""

from collections.abc import AsyncIterator, Awaitable, Callable

from agent_context_hub.adapters.native_content import at
from agent_context_hub.adapters.records import MAX_RECORD_BYTES, strict_json
from agent_context_hub.application.archive_selection import file_coverage
from agent_context_hub.application.archives import ArchiveService
from agent_context_hub.application.message_route_ports import RouteDirectory
from agent_context_hub.domain.archive import ArchiveGap, Projection, ReadEvidence, RecordInfo
from agent_context_hub.domain.endpoints import ContextSourceIdentity, bounded_text
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.message_routes import RouteError
from agent_context_hub.domain.models import RecordKind, SourceSession
from agent_context_hub.domain.record_snapshots import MaterializedRecordInfo, RecordManifest
from agent_context_hub.domain.record_sources import MAX_CODES, MAX_MATERIALIZED, MAX_RECORDS
from agent_context_hub.endpoints.registry import EndpointRegistry
from agent_context_hub.infrastructure.storage.record_format import encode_line


def _roles() -> dict[str, int]:
    return dict.fromkeys(("user", "agent", "other", "unknown"), 0)


def _size(count: int, size: int) -> None:
    if count > MAX_RECORDS:
        raise HubError(ErrorCode.INSPECT_RECORD_LIMIT)
    if size > MAX_MATERIALIZED:
        raise HubError(ErrorCode.INSPECT_BYTE_LIMIT)


def _code(values: set[str], value: object) -> None:
    # Only explicit metadata codes are printable. Free text in a malformed record stays private.
    if (
        isinstance(value, str)
        and bounded_text(value, 128)
        and all(c.isascii() and (c.isalnum() or c in "_-.") for c in value)
    ):
        values.add(value)
        if len(values) > MAX_CODES:
            raise HubError(ErrorCode.INSPECT_TYPE_LIMIT)


async def _file_stats(
    source: SourceSession,
    source_id: str,
    projection: Projection,
    evidence: ReadEvidence,
    gaps: tuple[ArchiveGap, ...],
    read: Callable[[RecordInfo], Awaitable[bytes]],
) -> dict[str, object]:
    _size(len(projection.records), evidence.observation.size)
    roles = _roles()
    unknown: set[str] = set()
    for record in projection.records:
        kinds = {p.kind for p in record.parts}
        if RecordKind.USER in kinds and RecordKind.ASSISTANT not in kinds:
            role = "user"
        elif RecordKind.ASSISTANT in kinds and RecordKind.USER not in kinds:
            role = "agent"
        elif kinds == {RecordKind.UNKNOWN}:
            role = "unknown"
        else:
            role = "other"
        roles[role] += 1
        if (
            RecordKind.UNKNOWN not in kinds
            or record.position.end - record.position.start > MAX_RECORD_BYTES
        ):
            continue
        raw = await read(record)
        try:
            parsed = strict_json(raw)
        except ValueError, RecursionError:
            continue
        for part in record.parts:
            if part.kind == RecordKind.UNKNOWN:
                try:
                    node = at(parsed, part.pointer)
                except KeyError, IndexError, TypeError, ValueError, HubError:
                    # The parser already marked this field unknown; it may have no type code.
                    continue
                if isinstance(node, dict):
                    _code(unknown, node.get("type"))
    coverage, limits = file_coverage(evidence, gaps)
    return {
        "endpoint": source.identity.endpoint,
        "source_id": source_id,
        "representation": "native_bytes",
        "storage_format": source.source_format,
        "storage_version": None,
        "reader_version": projection.parser_version,
        "record_count": len(projection.records),
        "roles": roles,
        "unknown_type_codes": sorted(unknown),
        "gaps": len(gaps),
        "limits": limits,
        "coverage_complete": coverage["complete"],
    }


async def inspect_snapshot(archives: ArchiveService, snapshot_id: str) -> dict[str, object]:
    if not bounded_text(snapshot_id, 128):
        raise RouteError("invalid_input")
    manifest = await archives.manifest(snapshot_id)
    if isinstance(manifest, RecordManifest):
        _size(manifest.record_count, manifest.evidence.materialized_size)
        view = await archives.record_view(manifest)
        roles = _roles()
        unknown: set[str] = set()
        for entry in view.projection.records:
            if not isinstance(entry, MaterializedRecordInfo) or entry.message_role not in roles:
                raise HubError(ErrorCode.STORAGE_CORRUPT)
            roles[entry.message_role] += 1
            if entry.message_role == "unknown" or "unsupported_record_semantics" in entry.issues:
                _code(unknown, entry.native_type)
        e = manifest.evidence
        return {
            "endpoint": manifest.source.provider,
            "source_id": manifest.source.identity.key,
            "representation": e.representation,
            "storage_format": manifest.source.storage_format,
            "storage_version": manifest.source.storage_version,
            "reader_version": manifest.source.reader_version,
            "record_count": manifest.record_count,
            "roles": roles,
            "unknown_type_codes": sorted(unknown),
            "gaps": len(manifest.gaps),
            "limits": list(e.limits),
            "coverage_complete": e.coverage_complete
            and not e.limits
            and not any(g.blocking for g in manifest.gaps),
        }
    _size(manifest.record_count, manifest.evidence.observation.size)
    await archives.verify(snapshot_id)
    reader = await archives.snapshot_reader(snapshot_id)
    return await _file_stats(
        manifest.source, manifest.source_key, reader.projection, manifest.evidence, manifest.gaps,
        reader.record_bytes,
    )


async def inspect_source(
    archives: ArchiveService,
    directory: RouteDirectory | None,
    registry: EndpointRegistry,
    name: str,
    source_id: str,
) -> dict[str, object]:
    identity = (
        ContextSourceIdentity.parse(source_id)
        if ":" in source_id
        else ContextSourceIdentity(name, source_id)
    )
    if identity.endpoint != name:
        raise RouteError("invalid_input")
    registered = registry.find(name)
    if registered is None or (
        registered.file_format is None and registered.record_provider is None
    ):
        raise RouteError("endpoint_capability_missing")
    if registered.record_provider is not None:
        provider = registry.records(identity)
        async with provider.open(identity.native_id) as live:
            src, scope = live.source, live.scope
            if src.identity != identity:
                raise RouteError("source_identity_changed")
            roles = _roles()
            unknown_codes: set[str] = set()
            count = size = 0
            async for record in live.records():
                count += 1
                _size(count, size)
                line = record.line
                if not set(line.flags).issubset(scope.limits):
                    raise HubError(ErrorCode.STORAGE_CORRUPT)
                try:
                    size += len(encode_line(line))
                except HubError as exc:
                    if exc.code == ErrorCode.SNAPSHOT_LIMIT:
                        raise HubError(ErrorCode.INSPECT_ROW_LIMIT) from exc
                    raise
                _size(count, size)
                roles[line.role] += 1
                if line.role == "unknown" or "unsupported_record_semantics" in record.issues:
                    _code(unknown_codes, line.native.type)
            if live.source != src or live.scope != scope:
                raise RouteError("source_identity_changed")
            return {
                "endpoint": name,
                "source_id": identity.key,
                "representation": scope.representation,
                "storage_format": src.storage_format,
                "storage_version": src.storage_version,
                "reader_version": src.reader_version,
                "record_count": count,
                "roles": roles,
                "unknown_type_codes": sorted(unknown_codes),
                "gaps": 0,
                "limits": list(scope.limits),
                "coverage_complete": scope.coverage_complete and not scope.limits,
            }
    if directory is None:
        raise RouteError("session_inventory_unavailable")
    target = await directory.identify(identity.key)
    sources = archives.sources
    initial = await sources.observe(target.source_path)
    _size(0, initial.size)
    source = await sources.probe(target.source_path)
    file_identity = (source.identity.endpoint, source.identity.session_id)
    if file_identity != (target.endpoint, target.native_id):
        raise RouteError("source_identity_changed")
    content = bytearray()
    async with sources.open(target.source_path) as file:
        if file.observation != initial:
            raise RouteError("source_identity_changed")

        async def chunks() -> AsyncIterator[bytes]:
            lines = 0
            while block := await file.read():
                lines += block.count(b"\n")
                _size(lines, len(content) + len(block))
                content.extend(block)
                yield block
            _size(lines + int(bool(content) and not content.endswith(b"\n")), len(content))

        projection = await sources.project(source, chunks())
        evidence = await file.finish(None)

    async def raw(record: RecordInfo) -> bytes:
        return bytes(content[record.position.start : record.position.end])

    return await _file_stats(source, target.session_id, projection, evidence, projection.gaps, raw)
