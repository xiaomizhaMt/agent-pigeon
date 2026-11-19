"""Canonical v3 JSON, checked independently of native client code."""

import hashlib
import json
from dataclasses import asdict

from pydantic import TypeAdapter

from agent_context_hub.adapters.records import strict_json
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.models import ObjectRef
from agent_context_hub.domain.record_snapshots import (
    IndexBlock,
    IndexedRecord,
    RecordIndex,
    RecordManifest,
    StagedObject,
)
from agent_context_hub.domain.record_sources import (
    MAX_INDEX,
    MAX_ROW,
    NeutralLine,
    RecordSource,
    bound,
    require,
)

SOURCE = TypeAdapter(RecordSource)
MANIFEST = TypeAdapter(RecordManifest)
ROOT = TypeAdapter(RecordIndex)
BLOCK = TypeAdapter(IndexBlock)
LINE = TypeAdapter(NeutralLine)


def canonical(value: object) -> bytes:
    try:
        return (
            json.dumps(
                value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
            )
            + "\n"
        ).encode("utf-8", "strict")
    except (TypeError, ValueError, RecursionError) as exc:
        raise HubError(ErrorCode.STORAGE_CORRUPT) from exc


def checked_json[T](adapter: TypeAdapter[T], raw: bytes, maximum: int) -> T:
    require(len(raw) <= maximum)
    try:
        # strict_json also rejects duplicate keys and non-finite floats.
        fields = strict_json(raw)
        for key in ("format_version", "v"):
            if key in fields:
                require(type(fields[key]) is int)
        evidence = fields.get("evidence")
        if isinstance(evidence, dict) and "evidence_version" in evidence:
            require(type(evidence["evidence_version"]) is int)
        return adapter.validate_json(raw, strict=True, extra="forbid")
    except (ValueError, TypeError, RecursionError, HubError) as exc:
        raise HubError(ErrorCode.STORAGE_CORRUPT) from exc


def source_document(source: RecordSource) -> str:
    return canonical({"format_version": 3, **asdict(source)}).decode("utf-8")


def decode_source(raw: str) -> RecordSource:
    require(len(raw) <= MAX_INDEX)
    encoded = raw.encode("utf-8")
    require(len(encoded) <= MAX_INDEX)
    value = strict_json(encoded)
    if type(value.get("format_version")) is not int or value["format_version"] != 3:
        raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
    return checked_json(
        SOURCE, canonical({k: v for k, v in value.items() if k != "format_version"}), MAX_INDEX
    )


def encode_manifest(manifest: RecordManifest) -> bytes:
    fields = asdict(manifest)
    fields.pop("format_version")
    raw = b'{"format_version":3,' + canonical(fields)[1:]
    bound(len(raw) <= MAX_INDEX)
    return raw


def decode_manifest(raw: bytes) -> RecordManifest:
    return checked_json(MANIFEST, raw, MAX_INDEX)


def encode_line(line: NeutralLine) -> bytes:
    data = asdict(line)
    if line.native.span is None:
        data["native"].pop("span")
    raw = canonical(data)
    bound(len(raw) <= MAX_ROW)
    return raw


def decode_line(raw: bytes) -> NeutralLine:
    line = checked_json(LINE, raw, MAX_ROW)
    require(encode_line(line) == raw)
    return line


def content_ref(raw: bytes) -> ObjectRef:
    return ObjectRef(hashlib.sha256(raw).hexdigest(), len(raw))


def packet(data: bytes) -> StagedObject:
    return StagedObject(content_ref(data), data)


def set_digest(records: tuple[IndexedRecord, ...] | list[IndexedRecord]) -> str:
    digest = hashlib.sha256(b"agent-pigeon.record-set/1\0")
    for record in records:
        position = record.native_position.encode("utf-8")
        digest.update(len(position).to_bytes(4, "big"))
        digest.update(position)
        digest.update(bytes.fromhex(record.sha256))
    return digest.hexdigest()
