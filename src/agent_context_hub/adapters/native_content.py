"""Stable native field addressing and record-origin hashes."""

import hashlib
import json

from agent_context_hub.domain.archive import RecordInfo, SnapshotManifest
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.models import ObjectRef


def encoded(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode(
        "utf-8"
    )


def reference(raw: bytes) -> ObjectRef:
    return ObjectRef(hashlib.sha256(raw).hexdigest(), len(raw))


def origin(manifest: SnapshotManifest, record: RecordInfo, pointer: str) -> str:
    # Identical bytes at different positions are independent records. Snapshot IDs are not identity.
    return hashlib.sha256(
        encoded(
            (
                manifest.source_key,
                manifest.source_generation,
                record.position.start,
                record.sha256,
                record.native_session_id,
                pointer,
            )
        )
    ).hexdigest()


def at(value: object, pointer: str) -> object:
    for part in pointer.split("/")[1:]:
        key = part.replace("~1", "/").replace("~0", "~")
        if isinstance(value, dict):
            value = value[key]
        elif isinstance(value, list):
            value = value[int(key)]
        else:
            raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
    return value
