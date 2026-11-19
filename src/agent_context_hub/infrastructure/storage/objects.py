import asyncio
import hashlib
import os
from pathlib import Path

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.models import ByteRange, ObjectRef
from agent_context_hub.infrastructure.runtime.files import atomic_write, finish_io
from agent_context_hub.infrastructure.runtime.paths import StoreLayout


class FileObjects:
    def __init__(self, layout: StoreLayout) -> None:
        self.layout = layout

    @staticmethod
    def digest(body: bytes) -> str:
        return hashlib.sha256(body).hexdigest()

    def _path(self, reference: ObjectRef) -> Path:
        return self.layout.child("objects", reference.sha256[:2], reference.sha256[2:])

    def _read(self, reference: ObjectRef, byte_range: ByteRange | None) -> bytes:
        try:
            with self._path(reference).open("rb") as stream:
                if os.fstat(stream.fileno()).st_size != reference.size:
                    raise HubError(ErrorCode.STORAGE_CORRUPT)
                data = stream.read(reference.size + 1)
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

    async def digest_parts(self, references: tuple[ObjectRef, ...]) -> ObjectRef:
        def verify() -> ObjectRef:
            digest = hashlib.sha256()
            size = 0
            for reference in references:
                data = self._read(reference, None)
                digest.update(data)
                size += len(data)
            return ObjectRef(digest.hexdigest(), size)

        return await asyncio.to_thread(verify)

    async def digest_ranges(
        self, references: tuple[ObjectRef, ...], spans: tuple[ByteRange, ...]
    ) -> tuple[str, ...]:
        def verify() -> tuple[str, ...]:
            end = 0
            for span in spans:
                if span.start != end:
                    raise HubError(ErrorCode.STORAGE_CORRUPT)
                end = span.end
            if end != sum(ref.size for ref in references):
                raise HubError(ErrorCode.STORAGE_CORRUPT)
            result: list[str] = []
            digest = hashlib.sha256()
            position = 0
            for ref in references:
                data = self._read(ref, None)
                offset = 0
                while offset < len(data):
                    count = min(len(data) - offset, spans[len(result)].end - position)
                    digest.update(data[offset : offset + count])
                    offset += count
                    position += count
                    if position == spans[len(result)].end:
                        result.append(digest.hexdigest())
                        digest = hashlib.sha256()
            return tuple(result)

        return await asyncio.to_thread(verify)
