"""Stage a complete record snapshot, and read it back using only verified Hub objects."""

import hashlib
from dataclasses import asdict

from agent_context_hub.application.core_ports import ArchivePort, RecordSourceReader
from agent_context_hub.domain.archive import BranchView, ContentPart, Projection, RecordInfo
from agent_context_hub.domain.endpoints import ContextSourceIdentity
from agent_context_hub.domain.models import ByteRange, ObjectRef, RecordKind
from agent_context_hub.domain.record_snapshots import (
    BlockRange,
    IndexedRecord,
    MaterializedRecordInfo,
    PreparedSnapshot,
    RecordEvidence,
    RecordIndex,
    RecordManifest,
    RecordView,
    StagedObject,
)
from agent_context_hub.domain.record_sources import (
    MAX_CHUNK_RECORDS,
    MAX_INDEX,
    MAX_INDEX_TOTAL,
    MAX_MATERIALIZED,
    MAX_RECORDS,
    MAX_ROW,
    MAX_TOTAL_PARTS,
    CaptureScope,
    NeutralLine,
    bound,
    require,
)

from .record_format import (
    BLOCK,
    ROOT,
    canonical,
    checked_json,
    content_ref,
    decode_line,
    encode_line,
    encode_manifest,
    packet,
    set_digest,
)


def _index_chunks(
    records: list[IndexedRecord],
) -> tuple[tuple[StagedObject, ...], tuple[BlockRange, ...]]:
    packets: list[StagedObject] = []
    spans: list[BlockRange] = []
    total = 0
    start = 0
    while start < len(records):
        first = records[start]
        prefix = (
            b'{"first_ordinal":' + str(first.ordinal).encode() + b',"format_version":3,"records":['
        )
        body = bytearray(prefix)
        stop = start
        while stop < min(start + MAX_CHUNK_RECORDS, len(records)):
            item = canonical(asdict(records[stop])).rstrip(b"\n")
            size = len(body) + (stop != start) + len(item) + 3
            if size > MAX_INDEX:
                break
            if stop > start:
                body.extend(b",")
            body.extend(item)
            stop += 1
        bound(stop > start)
        body.extend(b"]}\n")
        staged = packet(bytes(body))
        total += staged.reference.size
        bound(total <= MAX_INDEX_TOTAL)
        last = records[stop - 1]
        spans.append(
            BlockRange(
                staged.reference,
                first.ordinal,
                last.ordinal,
                first.position.start,
                last.position.end,
            )
        )
        packets.append(staged)
        start = stop
    return tuple(packets), tuple(spans)


def _matches(line: NeutralLine, index: IndexedRecord, scope: CaptureScope) -> None:
    native = line.native
    require(
        (line.role, native.position, native.id, native.type, native.revision)
        == (index.role, index.native_position, index.native_id, index.native_type, index.revision)
    )
    require(set(line.flags).issubset(scope.limits))


def _record_info(line: NeutralLine, rec: IndexedRecord) -> RecordInfo:
    roles = {"user": RecordKind.USER, "agent": RecordKind.ASSISTANT, "other": RecordKind.UNKNOWN}
    parts = tuple(ContentPart(roles[p.label], f"/parts/{i}/text") for i, p in enumerate(line.parts))
    return MaterializedRecordInfo(
        rec.ordinal,
        rec.position,
        rec.sha256,
        rec.native_id,
        None,
        False,
        parts,
        timestamp=rec.timestamp,
        version=rec.revision,
        issues=rec.issues,
        message_role=rec.role,
        native_position=rec.native_position,
        native_type=rec.native_type,
        precision=rec.precision,
    )


class RecordArchiveFormat:
    """The reader returns structured rows from a single provider-owned read transaction."""

    @staticmethod
    def source_key(identity: ContextSourceIdentity) -> str:
        return hashlib.sha256(
            b"agent-pigeon.record-source/1\0" + identity.key.encode("utf-8")
        ).hexdigest()

    async def prepare(
        self,
        reader: RecordSourceReader,
        identity: ContextSourceIdentity,
        snapshot_id: str,
        generation: str,
        previous: str | None,
        captured_at: float,
    ) -> PreparedSnapshot:
        source, scope = reader.source, reader.scope
        require(source.identity == identity)
        data = bytearray()
        indexes: list[IndexedRecord] = []
        # Track encoded index bytes while collecting rows, before building any CAS object.
        index_size = 0
        total_parts = 0
        async for record in reader.records():
            bound(len(indexes) < MAX_RECORDS)
            line = record.line
            total_parts += len(line.parts)
            bound(total_parts <= MAX_TOTAL_PARTS)
            raw = encode_line(line)
            end = len(data) + len(raw)
            bound(end <= MAX_MATERIALIZED)
            pos = line.native.position
            item = IndexedRecord(
                len(indexes) + 1,
                ByteRange(len(data), end),
                content_ref(raw).sha256,
                pos,
                line.native.id,
                line.native.revision,
                line.role,
                record.precision,
                line.native.type,
                record.timestamp,
                record.issues,
            )
            _matches(line, item, scope)
            index_size += len(canonical(asdict(item)))
            bound(index_size <= MAX_INDEX_TOTAL)
            data.extend(raw)
            indexes.append(item)
        require(reader.source == source and reader.scope == scope)
        stream = tuple(packet(bytes(data[i : i + MAX_ROW])) for i in range(0, len(data), MAX_ROW))
        blocks, spans = _index_chunks(indexes)
        root = RecordIndex(
            3,
            "chunked/1",
            source.reader_version,
            len(indexes),
            len(data),
            spans,
            (),
            (source.storage_version,),
        )
        root_packet = packet(canonical(asdict(root)))
        bound(root_packet.reference.size <= MAX_INDEX)
        evidence = RecordEvidence(
            scope.snapshot_token,
            scope.representation,
            scope.selection_unit,
            scope.coverage_complete,
            scope.limits,
            indexes[0].native_position if indexes else None,
            indexes[-1].native_position if indexes else None,
            len(data),
            hashlib.sha256(data).hexdigest(),
            set_digest(indexes),
            "record_snapshot",
            1,
        )
        manifest = RecordManifest(
            3,
            snapshot_id,
            self.source_key(identity),
            source,
            generation,
            previous,
            captured_at,
            evidence,
            tuple(p.reference for p in stream),
            root_packet.reference,
            (),
            (),
            len(indexes),
        )
        return PreparedSnapshot(
            manifest, (*stream, *blocks, root_packet), packet(encode_manifest(manifest))
        )

    async def view(self, manifest: RecordManifest, store: ArchivePort) -> RecordView:
        evidence = manifest.evidence
        require(manifest.source_key == self.source_key(manifest.source.identity))
        root = checked_json(ROOT, await _verified(store, manifest.projection, MAX_INDEX), MAX_INDEX)
        require(
            (root.record_count, root.materialized_size, root.reader_version, root.gaps)
            == (
                manifest.record_count,
                evidence.materialized_size,
                manifest.source.reader_version,
                manifest.gaps,
            )
        )
        # Validate the bounded index and materialized byte stream once per view.
        records: list[IndexedRecord] = []
        for block in root.chunks:
            parsed = checked_json(BLOCK, await _verified(store, block.ref, MAX_INDEX), MAX_INDEX)
            require(parsed.first_ordinal == block.first_ordinal)
            offset = block.start
            for item in parsed.records:
                require(item.ordinal == len(records) + 1 and item.position.start == offset)
                offset = item.position.end
                records.append(item)
            require(len(records) == block.last_ordinal and offset == block.end)
        require(
            len(records) == manifest.record_count
            and set_digest(records) == evidence.record_set_sha256
        )
        require((records[0].native_position if records else None) == evidence.first_position)
        require((records[-1].native_position if records else None) == evidence.last_position)
        data = bytearray()
        for ref in manifest.objects:
            data.extend(await _verified(store, ref, MAX_ROW))
        require(
            len(data) == evidence.materialized_size
            and hashlib.sha256(data).hexdigest() == evidence.materialized_sha256
        )
        rows: list[bytes] = []
        infos: list[RecordInfo] = []
        empty_positions: set[int] = set()
        total_parts = 0
        for rec in records:
            raw = bytes(data[rec.position.start : rec.position.end])
            require(content_ref(raw).sha256 == rec.sha256)
            line = decode_line(raw)
            total_parts += len(line.parts)
            bound(total_parts <= MAX_TOTAL_PARTS)
            _matches(line, rec, evidence)
            if not any(part.text for part in line.parts):
                empty_positions.add(len(infos))
            infos.append(_record_info(line, rec))
            rows.append(raw)
        branch = BranchView("archive_order", tuple(range(1, len(infos) + 1)), "archive_order")
        projection = Projection(
            tuple(infos),
            (branch,),
            (),
            root.gaps,
            root.versions,
            parser_version=manifest.source.reader_version,
            format_version=3,
        )
        return RecordView(projection, tuple(rows), frozenset(empty_positions))


async def _verified(store: ArchivePort, ref: ObjectRef, maximum: int) -> bytes:
    bound(ref.size <= maximum)
    raw = await store.read(ref)
    require(content_ref(raw) == ref)
    return raw
