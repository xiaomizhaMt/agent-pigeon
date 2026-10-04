"""Deterministic original-text queries over fixed, already selected archive snapshots."""

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Protocol

from agent_context_hub.domain.archive import RecordInfo, RecordPointer, branch_records
from agent_context_hub.domain.browsing import (
    ORDINARY_KINDS,
    ExistingNote,
    PackCoverage,
    SearchCursor,
    SearchHit,
    SearchPage,
    coverage,
)
from agent_context_hub.domain.errors import ErrorCode, HubError

from .archives import ArchiveService

PACK_NOTICE = (
    "这是辅助提炼视图，不是完整原文，也不是接收证明。既有提炼逐条附来源指针；"
    "可用 read 回查，用 show/search 独立浏览。未引用不代表不重要。"
)


class TextFields(Protocol):
    def strings(self, record: RecordInfo, raw: bytes) -> Iterator[tuple[str, str]]: ...


@dataclass(frozen=True)
class PackEntry:
    evidence: RecordPointer
    kinds: tuple[str, ...]
    timestamp: str | None


@dataclass(frozen=True)
class ContextPack:
    snapshot_id: str
    source_generation: str
    branch: str
    notes: tuple[ExistingNote, ...]
    directory: tuple[PackEntry, ...]
    next_start: int | None
    coverage: PackCoverage
    gap_total: int
    start: int = 0
    limit: int = 20
    notice: str = PACK_NOTICE
    format: str = "ach.pack/1"


class BrowseService:
    def __init__(self, archives: ArchiveService, fields: TextFields) -> None:
        self.archives, self.fields = archives, fields

    async def _records(self, snapshot: str, branch: str) -> tuple[RecordInfo, ...]:
        manifest = await self.archives.manifest(snapshot)
        projection = await self.archives._projection(manifest)
        return tuple(
            r
            for r in branch_records(projection, branch)
            if any(p.kind in ORDINARY_KINDS for p in r.parts)
        )

    async def search(
        self,
        snapshot: str,
        query: str,
        *,
        branch: str = "all",
        cursor: SearchCursor | None = None,
        limit: int = 20,
    ) -> SearchPage:
        if not query or len(query) > 512 or type(limit) is not int or not 1 <= limit <= 100:
            raise HubError(ErrorCode.INVALID_INPUT)
        try:
            query_hash = self.archives.objects.digest(query.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise HubError(ErrorCode.INVALID_INPUT) from exc
        records = await self._records(snapshot, branch)
        current = cursor or SearchCursor(snapshot, branch, query_hash, 0)
        if (
            (current.snapshot_id, current.branch, current.query_sha256)
            != (snapshot, branch, query_hash)
            or not 0 <= current.record_index <= len(records)
            or current.match_index < 0
        ):
            raise HubError(ErrorCode.INVALID_INPUT)
        hits: list[SearchHit] = []
        scanned = 0
        scanned_bytes = 0
        for index in range(current.record_index, len(records)):
            record = records[index]
            evidence = RecordPointer(snapshot, record.ordinal, record.sha256)
            raw = await self.archives.record_bytes(snapshot, record)
            scanned += 1
            scanned_bytes += len(raw)
            match_index = 0
            skipped = current.match_index if index == current.record_index else 0
            for field, text in self.fields.strings(record, raw):
                position = 0
                while (found := text.find(query, position)) >= 0:
                    position = found + len(query)
                    if match_index >= skipped:
                        if len(hits) == limit:
                            return SearchPage(
                                snapshot,
                                branch,
                                tuple(hits),
                                SearchCursor(snapshot, branch, query_hash, index, match_index),
                                scanned,
                                len(records),
                                False,
                            )
                        start = max(0, found - 80)
                        hits.append(
                            SearchHit(
                                evidence,
                                field,
                                found,
                                position,
                                text[start : min(len(text), position + 80)],
                                start,
                            )
                        )
                    match_index += 1
            if skipped > match_index:
                raise HubError(ErrorCode.INVALID_INPUT)
            if index + 1 < len(records) and (
                scanned >= 256 or scanned_bytes >= 8 * 1024 * 1024 or len(hits) == limit
            ):
                return SearchPage(
                    snapshot,
                    branch,
                    tuple(hits),
                    SearchCursor(snapshot, branch, query_hash, index + 1),
                    scanned,
                    len(records),
                    False,
                )
        return SearchPage(snapshot, branch, tuple(hits), None, scanned, len(records), True)

    async def pack(
        self,
        snapshot: str,
        *,
        branch: str = "all",
        notes: tuple[ExistingNote, ...] = (),
        start: int = 0,
        limit: int = 20,
    ) -> ContextPack:
        records = await self._records(snapshot, branch)
        if (
            type(start) is not int
            or not 0 <= start <= len(records)
            or type(limit) is not int
            or not 1 <= limit <= 100
            or len(notes) > 32
        ):
            raise HubError(ErrorCode.INVALID_INPUT)
        by_ordinal = {r.ordinal: r for r in records}
        referenced: set[int] = set()
        for note in notes:
            if not note.text or len(note.text) > 2000 or not 1 <= len(note.evidence) <= 32:
                raise HubError(ErrorCode.INVALID_INPUT)
            try:
                note.text.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise HubError(ErrorCode.INVALID_INPUT) from exc
            for pointer in note.evidence:
                record = by_ordinal.get(pointer.ordinal)
                if (
                    pointer.snapshot_id != snapshot
                    or record is None
                    or pointer.sha256 != record.sha256
                ):
                    raise HubError(ErrorCode.INSUFFICIENT_EVIDENCE)
                await self.archives.record_bytes(snapshot, record)
                referenced.add(pointer.ordinal)
        manifest = await self.archives.manifest(snapshot)
        stop = min(start + limit, len(records))
        return ContextPack(
            snapshot,
            manifest.source_generation,
            branch,
            notes,
            tuple(
                PackEntry(
                    RecordPointer(snapshot, r.ordinal, r.sha256),
                    tuple(dict.fromkeys(p.kind.value for p in r.parts if p.kind in ORDINARY_KINDS)),
                    r.timestamp,
                )
                for r in records[start:stop]
            ),
            stop if stop < len(records) else None,
            coverage(tuple(r.ordinal for r in records), frozenset(referenced)),
            len(manifest.gaps),
            start,
            limit,
        )
