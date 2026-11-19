"""Deterministic original-text queries over fixed, already selected archive snapshots."""

from collections.abc import Iterator
from typing import Protocol

from agent_context_hub.domain.archive import RecordInfo, RecordPointer, branch_records
from agent_context_hub.domain.browsing import (
    ORDINARY_KINDS,
    SearchCursor,
    SearchHit,
    SearchPage,
)
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.record_snapshots import RecordManifest

from .archives import ArchiveService


class TextFields(Protocol):
    def strings(self, record: RecordInfo, raw: bytes) -> Iterator[tuple[str, str]]: ...


class BrowseService:
    def __init__(self, archives: ArchiveService, fields: TextFields) -> None:
        self.archives, self.fields = (archives, fields)

    async def search(
        self,
        snapshot: str,
        query: str,
        *,
        branch: str = "all",
        cursor: SearchCursor | None = None,
        limit: int = 20,
    ) -> SearchPage:
        if not query or len(query) > 512 or type(limit) is not int or (not 1 <= limit <= 100):
            raise HubError(ErrorCode.INVALID_INPUT)
        try:
            query_hash = self.archives.objects.digest(query.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise HubError(ErrorCode.INVALID_INPUT) from exc
        reader = await self.archives.snapshot_reader(snapshot)
        records = branch_records(reader.projection, branch)
        scope: str
        if isinstance(reader.manifest, RecordManifest):
            scope = reader.manifest.evidence.representation
        else:
            scope = "ordinary_native_string_values"
            records = tuple(r for r in records if any(p.kind in ORDINARY_KINDS for p in r.parts))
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
            raw = await reader.record_bytes(record)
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
                                scope=scope,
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
                    scope=scope,
                )
        return SearchPage(
            snapshot, branch, tuple(hits), None, scanned, len(records), True, scope=scope
        )
