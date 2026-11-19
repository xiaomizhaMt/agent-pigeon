"""Versioned owned formats, independent of native client JSONL formats."""

import json
from dataclasses import asdict

from agent_context_hub.domain.archive import (
    ArchivedDependency,
    ArchiveGap,
    BranchView,
    ContentPart,
    Dependency,
    FileObservation,
    Projection,
    ReadEvidence,
    RecordInfo,
    SnapshotManifest,
)
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.models import (
    ByteRange,
    ObjectRef,
    ProjectKey,
    RecordKind,
    SourceSession,
)
from agent_context_hub.domain.record_snapshots import RecordManifest
from agent_context_hub.domain.record_sources import RecordSource
from agent_context_hub.infrastructure.runtime.files import json_bytes
from agent_context_hub.infrastructure.runtime.values import (
    boolean,
    identity,
    integer,
    mapping,
    number,
    sequence,
    string,
)

from . import record_format
from .record_archive import RecordArchiveFormat


def nullable_string(value: object) -> str | None:
    return None if value is None else string(value)


def source_session(value: object) -> SourceSession:
    d = mapping(value)
    return SourceSession(
        identity(d["identity"]),
        ProjectKey(string(d["project"])),
        nullable_string(d["title"]),
        string(d["source_locator"]),
        string(d["source_format"]),
        tuple(string(item) for item in sequence(d.get("session_ids", []))),
    )


def reference(value: object) -> ObjectRef:
    d = mapping(value)
    return ObjectRef(string(d["sha256"]), integer(d["size"]))


def archived_source(raw: str) -> SourceSession | RecordSource:
    if raw.startswith('{"format_version":'):
        return record_format.decode_source(raw)
    data = json.loads(raw)
    if isinstance(data, dict) and "format_version" in data:
        return record_format.decode_source(raw)
    return source_session(data)


def gap(value: object) -> ArchiveGap:
    d = mapping(value)
    return ArchiveGap(
        string(d["code"]),
        None if d["start"] is None else integer(d["start"]),
        None if d["end"] is None else integer(d["end"]),
        None if d["record"] is None else integer(d["record"]),
        boolean(d.get("blocking", True)),
    )


def dependency(value: object) -> Dependency:
    d = mapping(value)
    return Dependency(
        integer(d["record"]),
        string(d["pointer"]),
        string(d["locator"]),
        nullable_string(d.get("session_id")),
    )


def file_observation(value: object) -> FileObservation:
    d = mapping(value)
    return FileObservation(string(d["file_id"]), integer(d["size"]), integer(d["modified_ns"]))


def record(value: object) -> RecordInfo:
    d = mapping(value)
    span = mapping(d["position"])
    parts = []
    for item in sequence(d["parts"]):
        p = mapping(item)
        parts.append(
            ContentPart(
                RecordKind(string(p["kind"])), string(p["pointer"]), nullable_string(p["call_id"])
            )
        )
    return RecordInfo(
        integer(d["ordinal"]),
        ByteRange(integer(span["start"]), integer(span["end"])),
        string(d["sha256"]),
        nullable_string(d["native_id"]),
        nullable_string(d["parent_id"]),
        boolean(d["sidechain"]),
        tuple(parts),
        nullable_string(d["timestamp"]),
        nullable_string(d["version"]),
        tuple(string(i) for i in sequence(d["issues"])),
        nullable_string(d.get("native_session_id")),
        nullable_string(d.get("message_id")),
        nullable_string(d.get("message_role")),
        string(d.get("parent_relation", "parent")),
    )


class ArchiveCodec:
    records = RecordArchiveFormat()

    @staticmethod
    def encode_projection(value: Projection) -> bytes:
        data = asdict(value)
        version = data.pop("format_version")
        if version == 1:
            # Retain the exact v1 serialization used in its immutable object hash.
            for r in data["records"]:
                for key in ("native_session_id", "message_id", "message_role", "parent_relation"):
                    r.pop(key)
            for d in data["dependencies"]:
                d.pop("session_id")
            for g in data["gaps"]:
                g.pop("blocking")
        return json_bytes({"format_version": version, **data})

    @staticmethod
    def decode_projection(raw: bytes) -> Projection:
        try:
            d = mapping(json.loads(raw.decode("utf-8")))
            version = integer(d["format_version"])
            parser_version = integer(d["parser_version"])
            if (version, parser_version) not in ((1, 1), (2, 2), (2, 3), (2, 4), (2, 5)):
                raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
            branches = []
            for item in sequence(d["branches"]):
                b = mapping(item)
                branches.append(
                    BranchView(
                        string(b["branch_id"]),
                        tuple(integer(i) for i in sequence(b["records"])),
                        string(b["status"]),
                    )
                )
            records = tuple(record(r) for r in sequence(d["records"]))
            end = 0
            for n, r in enumerate(records, 1):
                if r.ordinal != n or r.position.start != end:
                    raise HubError(ErrorCode.STORAGE_CORRUPT)
                ObjectRef(r.sha256, r.position.end - r.position.start)
                end = r.position.end
            if any(i < 1 or i > len(records) for b in branches for i in b.records):
                raise HubError(ErrorCode.STORAGE_CORRUPT)
            return Projection(
                records,
                tuple(branches),
                tuple(dependency(i) for i in sequence(d["dependencies"])),
                tuple(gap(i) for i in sequence(d["gaps"])),
                tuple(string(i) for i in sequence(d["versions"])),
                parser_version,
                version,
            )
        except (ValueError, KeyError, TypeError, RecursionError) as exc:
            raise HubError(ErrorCode.STORAGE_CORRUPT) from exc

    @staticmethod
    def encode_manifest(value: SnapshotManifest | RecordManifest) -> bytes:
        if isinstance(value, RecordManifest):
            return record_format.encode_manifest(value)
        data = asdict(value)
        if value.format_version == 1:
            data["source"].pop("session_ids")
            for d in data["dependencies"]:
                d["source"].pop("session_id")
                d.pop("source_error")
            for g in data["gaps"]:
                g.pop("blocking")
        return json_bytes(data)

    @staticmethod
    def decode_manifest(raw: bytes) -> SnapshotManifest | RecordManifest:
        if raw.startswith(b'{"format_version":3,'):
            return record_format.decode_manifest(raw)
        try:
            d = mapping(json.loads(raw.decode("utf-8")))
            version = integer(d["format_version"])
            if version == 3:
                return record_format.decode_manifest(raw)
            if version not in (1, 2):
                raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
            e = mapping(d["evidence"])
            o = mapping(e["observation"])
            observation = FileObservation(
                string(o["file_id"]), integer(o["size"]), integer(o["modified_ns"])
            )
            evidence = ReadEvidence(
                observation,
                integer(e["complete_end"]),
                string(e["sha256"]),
                string(e["complete_sha256"]),
                nullable_string(e["previous_prefix_sha256"]),
            )
            dependencies = []
            for item in sequence(d["dependencies"]):
                a = mapping(item)
                dependencies.append(
                    ArchivedDependency(
                        dependency(a["source"]),
                        tuple(reference(r) for r in sequence(a["objects"])),
                        integer(a["size"]),
                        nullable_string(a["sha256"]),
                        string(a["status"]),
                        file_observation(a["observation"])
                        if a.get("observation") is not None
                        else None,
                        nullable_string(a.get("source_error")),
                    )
                )
            result = SnapshotManifest(
                string(d["snapshot_id"]),
                string(d["source_key"]),
                source_session(d["source"]),
                string(d["source_generation"]),
                nullable_string(d["previous_snapshot"]),
                number(d["captured_at"]),
                evidence,
                tuple(reference(i) for i in sequence(d["objects"])),
                reference(d["projection"]),
                tuple(dependencies),
                tuple(gap(i) for i in sequence(d["gaps"])),
                integer(d["record_count"]),
                version,
            )
            if (
                not 0 <= evidence.complete_end <= observation.size
                or sum(r.size for r in result.objects) != observation.size
            ):
                raise HubError(ErrorCode.STORAGE_CORRUPT)
            if any(sum(r.size for r in a.objects) != a.size for a in result.dependencies):
                raise HubError(ErrorCode.STORAGE_CORRUPT)
            return result
        except (ValueError, KeyError, TypeError, RecursionError) as exc:
            raise HubError(ErrorCode.STORAGE_CORRUPT) from exc
