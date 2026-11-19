"""Strict, bounded JSONL framing shared by source adapters."""

import json
from dataclasses import dataclass
from typing import Protocol

from agent_context_hub.domain.archive import (
    BranchView,
    ContentPart,
    Dependency,
    RecordInfo,
)

MAX_RECORD_BYTES = 8 * 1024 * 1024


def obj(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


def text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def strict_json(raw: bytes) -> dict[str, object]:
    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        value: dict[str, object] = {}
        for key, item in items:
            if key in value:
                raise ValueError("duplicate_key")
            value[key] = item
        return value

    def invalid(value: str) -> object:
        raise ValueError("non_json_number")

    value = json.loads(
        raw.decode("utf-8", errors="strict"), object_pairs_hook=pairs, parse_constant=invalid
    )
    if not isinstance(value, dict):
        raise ValueError("record_not_object")
    return value


@dataclass(frozen=True)
class Interpretation:
    parts: tuple[ContentPart, ...]
    native_id: str | None = None
    parent_id: str | None = None
    sidechain: bool = False
    timestamp: str | None = None
    version: str | None = None
    dependencies: tuple[Dependency, ...] = ()
    issues: tuple[str, ...] = ()
    native_session_id: str | None = None
    message_id: str | None = None
    message_role: str | None = None
    parent_relation: str = "parent"
    nonblocking_issues: tuple[str, ...] = ()


class RecordParser(Protocol):
    def session_identifier(self, value: dict[str, object]) -> object: ...

    def interpret(self, value: dict[str, object], ordinal: int) -> Interpretation: ...

    def branches(self, records: tuple[RecordInfo, ...]) -> tuple[BranchView, ...]: ...
