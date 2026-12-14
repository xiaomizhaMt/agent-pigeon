"""Offline self-check for the documented synthetic JSONL format."""

import os
import re
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from agent_context_hub.adapters.records import strict_json
from agent_context_hub.domain.endpoints import bounded_text
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.record_sources import (
    MAX_CODES,
    MAX_MATERIALIZED,
    MAX_RECORDS,
    MAX_ROW,
    Role,
)

FIELDS = {"v", "id", "role", "text", "at", "type"}


@dataclass(frozen=True)
class SampleRow:
    id: str
    role: Role
    text: str
    at: str | None
    type: str


def sample_rows(path: Path) -> Iterator[SampleRow]:
    """Fully consume the iterator to verify the captured file boundary."""
    identifiers: set[str] = set()
    try:
        if not path.is_file():
            raise HubError(ErrorCode.PATH_UNAVAILABLE)
        with path.open("rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise HubError(ErrorCode.PATH_UNAVAILABLE)
            if before.st_size > MAX_MATERIALIZED:
                raise HubError(ErrorCode.INSPECT_BYTE_LIMIT)
            count_bytes = 0
            while line := stream.readline(MAX_ROW + 1):
                count_bytes += len(line)
                if count_bytes > MAX_MATERIALIZED:
                    raise HubError(ErrorCode.INSPECT_BYTE_LIMIT)
                if len(line) > MAX_ROW:
                    raise HubError(ErrorCode.INSPECT_ROW_LIMIT)
                if len(identifiers) >= MAX_RECORDS:
                    raise HubError(ErrorCode.INSPECT_RECORD_LIMIT)
                row = strict_json(line)
                token, role = row.get("id"), row.get("role")
                text, at, kind = row.get("text"), row.get("at"), row.get("type")
                if (
                    set(row) != FIELDS
                    or type(row["v"]) is not int
                    or row["v"] != 1
                    or not isinstance(token, str)
                    or len(token) > 128
                    or not bounded_text(token, 512)
                    or token in identifiers
                    or role not in ("user", "agent", "other", "unknown")
                    or not isinstance(text, str)
                    or len(text.encode("utf-8")) > MAX_ROW
                    or not isinstance(kind, str)
                    or not re.fullmatch(r"[a-z0-9_]{1,64}", kind)
                    or (at is not None and not isinstance(at, str))
                ):
                    raise HubError(ErrorCode.INVALID_INPUT)
                if isinstance(at, str):
                    if not bounded_text(at, 128):
                        raise HubError(ErrorCode.INVALID_INPUT)
                    datetime.fromisoformat(at)
                identifiers.add(token)
                yield SampleRow(token, role, text, at, kind)
            after = os.fstat(stream.fileno())
            if (before.st_mtime_ns, before.st_size) != (
                after.st_mtime_ns,
                after.st_size,
            ) or count_bytes != before.st_size:
                raise HubError(ErrorCode.SOURCE_UNSTABLE)
    except OSError as exc:
        raise HubError(ErrorCode.PATH_UNAVAILABLE) from exc
    except (ValueError, RecursionError) as exc:
        raise HubError(ErrorCode.INVALID_INPUT) from exc


def inspect_sample(path: Path) -> dict[str, object]:
    roles = dict.fromkeys(("user", "agent", "other", "unknown"), 0)
    unknown: set[str] = set()
    for row in sample_rows(path):
        roles[row.role] += 1
        if row.type != "message":
            unknown.add(row.type)
            if len(unknown) > MAX_CODES:
                raise HubError(ErrorCode.INSPECT_TYPE_LIMIT)
    return {
        "endpoint": "sample",
        "source_id": path.as_posix(),
        "representation": "rendered_records",
        "storage_format": "agent-pigeon.sample",
        "storage_version": "1",
        "reader_version": 1,
        "record_count": sum(roles.values()),
        "roles": roles,
        "unknown_type_codes": sorted(unknown),
        "gaps": 0,
        "limits": [],
        "coverage_complete": True,
    }
