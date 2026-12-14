"""Example read-only adapter for explicitly configured synthetic exports.

Copy and adapt this module into your own endpoint package. The Hub never imports examples.
"""

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from agent_context_hub.domain.endpoints import (
    ContextSourceIdentity,
    EndpointCapability,
    EndpointDescription,
)
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.record_sources import (
    CapturedRecord,
    CaptureScope,
    ListedRecordSource,
    NativePosition,
    NeutralLine,
    RecordSource,
    TextPart,
)
from agent_context_hub.endpoints.registry import Registration
from agent_context_hub.endpoints.sample import sample_rows

NAME = "example_notes"


@dataclass(frozen=True)
class ExportReader:
    source: RecordSource
    scope: CaptureScope
    rows: tuple[CapturedRecord, ...]

    async def records(self) -> AsyncIterator[CapturedRecord]:
        for row in self.rows:
            yield row


class ExportProvider:
    def __init__(self, exports: Mapping[str, tuple[str, Path]]) -> None:
        # The application selects IDs and files. An MCP argument only selects an ID.
        self._exports = dict(exports)
        for local_id in self._exports:
            ContextSourceIdentity(NAME, local_id)

    def accepts_id(self, native_id: str) -> bool:
        return native_id in self._exports

    async def list_sources(self, limit: int) -> tuple[ListedRecordSource, ...]:
        """Discovery uses only configured names. Opening a conversation is a separate action."""
        if len(self._exports) > limit:
            raise HubError(ErrorCode.SNAPSHOT_LIMIT)
        return tuple(
            ListedRecordSource(key, title=title) for key, (title, _) in self._exports.items()
        )

    @asynccontextmanager
    async def open(self, native_id: str) -> AsyncIterator[ExportReader]:
        if not self.accepts_id(native_id):
            raise HubError(ErrorCode.PATH_UNAVAILABLE)
        yield await asyncio.to_thread(self._read, native_id)

    def _read(self, native_id: str) -> ExportReader:
        title, path = self._exports[native_id]
        snapshot = hashlib.sha256()
        records = []
        for index, row in enumerate(sample_rows(path)):
            original = json.dumps(asdict(row), ensure_ascii=False, sort_keys=True).encode("utf-8")
            snapshot.update(original + b"\n")
            label = row.role if row.role in ("user", "agent") else "other"
            parts = (TextPart(label, row.text),) if row.text else ()
            native = NativePosition(position=str(index), id=row.id, type=row.type, revision=None)
            issues = () if row.type == "message" else ("unsupported_record_semantics",)
            records.append(
                CapturedRecord(NeutralLine(row.role, parts, native, ()), "exact", row.at, issues)
            )
        source = RecordSource(
            NAME,
            native_id,
            "configured-export:" + native_id,
            title,
            None,
            "agent-pigeon.sample",
            "1",
            1,
        )
        scope = CaptureScope(snapshot.hexdigest(), "rendered_records", "record", True, ())
        return ExportReader(source, scope, tuple(records))


def registration(exports: Mapping[str, tuple[str, Path]]) -> Registration:
    description = EndpointDescription(
        NAME, "Example notes", frozenset({EndpointCapability.CONTEXT_READ})
    )
    return Registration(description, record_provider=ExportProvider(exports))
