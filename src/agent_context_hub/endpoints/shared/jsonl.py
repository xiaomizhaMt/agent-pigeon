"""Discovery observations from formats that share bounded JSONL framing."""

import hashlib
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from agent_context_hub.adapters.records import (
    MAX_RECORD_BYTES,
    Interpretation,
    RecordParser,
    strict_json,
)
from agent_context_hub.domain.archive import (
    ArchiveGap,
    ContentPart,
    Dependency,
    Projection,
    RecordInfo,
)
from agent_context_hub.domain.models import ByteRange, RecordKind, SourceSession


@dataclass(frozen=True)
class Header:
    session_id: str
    cwd: str | None = None
    rename: tuple[Literal["title", "agent_name"], str | None] | None = None


class JsonlFormat(Protocol):
    @property
    def parser(self) -> RecordParser: ...

    @property
    def multiple_session_ids(self) -> bool: ...

    def default_roots(self, home: Path) -> tuple[Path, ...]: ...

    def header(self, data: dict[str, object]) -> Header | None: ...

    def tool_starts_turn(self, raw: bytes) -> bool: ...

    def title(
        self,
        path: Path,
        session_id: str,
        observed: str | None,
        index_title: Callable[[Path, str], str | None],
    ) -> str | None: ...

    def dependency_roots(
        self,
        source: SourceSession,
        session_id: str | None,
    ) -> tuple[Path, Path]: ...


async def project_records(
    source: SourceSession, chunks: AsyncIterator[bytes], parser: RecordParser
) -> Projection:
    records: list[RecordInfo] = []
    gaps: list[ArchiveGap] = []
    dependencies: list[Dependency] = []
    pending = bytearray()
    digest = hashlib.sha256()
    start = 0
    end = 0
    oversized = False

    def finish(complete: bool) -> None:
        nonlocal start, digest, oversized
        ordinal = len(records) + 1
        value = Interpretation((ContentPart(RecordKind.UNKNOWN, ""),))
        issue: str | None = None
        if not complete:
            issue = "incomplete_tail"
        elif oversized:
            issue = "record_too_large_to_interpret"
        else:
            try:
                data = strict_json(bytes(pending))
                value = parser.interpret(data, ordinal)
                native_session = parser.session_identifier(data)
                valid_ids = source.session_ids or (source.identity.session_id,)
                if native_session is not None and native_session not in valid_ids:
                    issue = "session_identity_mismatch"
            except ValueError, TypeError, RecursionError, OverflowError:
                issue = "invalid_record"
        blocking_issues = value.issues + ((issue,) if issue else ())
        issues = tuple(dict.fromkeys((*blocking_issues, *value.nonblocking_issues)))
        record = RecordInfo(
            ordinal,
            ByteRange(start, end),
            digest.hexdigest(),
            value.native_id,
            value.parent_id,
            value.sidechain,
            value.parts,
            value.timestamp,
            value.version,
            issues,
            value.native_session_id,
            value.message_id,
            value.message_role,
            value.parent_relation,
        )
        records.append(record)
        dependencies.extend(value.dependencies)
        gaps.extend(
            ArchiveGap(code, start, end, ordinal, blocking=code in blocking_issues)
            for code in issues
        )
        pending.clear()
        start = end
        digest = hashlib.sha256()
        oversized = False

    async for chunk in chunks:
        offset = 0
        while offset < len(chunk):
            newline = chunk.find(b"\n", offset)
            stop = len(chunk) if newline == -1 else newline + 1
            piece = chunk[offset:stop]
            digest.update(piece)
            end += len(piece)
            if not oversized and len(pending) + len(piece) <= MAX_RECORD_BYTES:
                pending.extend(piece)
            else:
                oversized = True
                pending.clear()
            offset = stop
            if newline != -1:
                finish(True)
    if end > start:
        finish(False)
    frozen = tuple(records)
    branches = parser.branches(frozen)
    ids: dict[str, int] = {}
    for record in records:
        if record.native_id:
            if record.native_id in ids:
                gaps.append(ArchiveGap("duplicate_native_id", record=record.ordinal))
            ids[record.native_id] = record.ordinal
    for record in records:
        if record.parent_id and (
            record.parent_id not in ids or ids[record.parent_id] >= record.ordinal
        ):
            gaps.append(ArchiveGap("unresolved_parent", record=record.ordinal))
    if sum(b.status == "candidate" for b in branches) > 1:
        gaps.append(ArchiveGap("active_branch_unknown"))
    if any(b.status == "ambiguous" for b in branches):
        gaps.append(ArchiveGap("branch_structure_unresolved"))
    return Projection(
        frozen,
        branches,
        tuple(dependencies),
        tuple(gaps),
        tuple(sorted({r.version for r in records if r.version})),
    )
