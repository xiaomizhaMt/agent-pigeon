import asyncio
import hashlib
from pathlib import Path

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.models import ByteRange, ObjectRef
from agent_context_hub.infrastructure.runtime.files import atomic_write, finish_io
from agent_context_hub.infrastructure.runtime.paths import StoreLayout


class FileObjects:
    def __init__(self, layout: StoreLayout) -> None:
        self.layout = layout

    def _path(self, reference: ObjectRef) -> Path:
        return self.layout.child("objects", reference.sha256[:2], reference.sha256[2:])

    def _read(self, reference: ObjectRef, byte_range: ByteRange | None) -> bytes:
        try:
            data = self._path(reference).read_bytes()
        except OSError as exc:
            raise HubError(ErrorCode.STORAGE_CORRUPT) from exc
        if len(data) != reference.size or hashlib.sha256(data).hexdigest() != reference.sha256:
            raise HubError(ErrorCode.STORAGE_CORRUPT)
        if byte_range is None:
            return data
        if byte_range.end > len(data):
            raise HubError(ErrorCode.INVALID_INPUT)
        return data[byte_range.start : byte_range.end]

    def _put(self, body: bytes) -> ObjectRef:
        reference = ObjectRef(hashlib.sha256(body).hexdigest(), len(body))
        path = self._path(reference)
        if path.exists():
            self._read(reference, None)
            return reference
        path.parent.mkdir(exist_ok=True)
        # The owning service serializes publication; identical hashes retain one immutable value.
        atomic_write(self.layout, path, body)
        return reference

    async def put(self, body: bytes) -> ObjectRef:
        return await finish_io(lambda: self._put(body))

    async def read(self, reference: ObjectRef, byte_range: ByteRange | None = None) -> bytes:
        return await asyncio.to_thread(self._read, reference, byte_range)
