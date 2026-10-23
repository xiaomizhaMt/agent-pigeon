"""Shared read-only handles, fixed upper bounds, and a second-pass consistency check."""

import asyncio
import ctypes
import hashlib
import ntpath
import os
import stat
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import BinaryIO

from agent_context_hub.domain.archive import FileObservation, ReadEvidence
from agent_context_hub.domain.errors import ErrorCode, HubError

from .files import finish_io

CHUNK_BYTES = 1024 * 1024


def native_read_path(path: Path) -> Path:
    """Use Windows long-path I/O for an already resolved local path, without changing its key."""
    raw = str(path)
    if os.name != "nt" or len(raw.encode("utf-16-le", "surrogatepass")) // 2 < 260:
        return path
    if (
        len(path.drive) != 2
        or path.drive[1] != ":"
        or not path.drive[0].isascii()
        or not path.drive[0].isalpha()
        or path.root != "\\"
        or any(part in (".", "..") for part in path.parts)
        or ntpath.isreserved(raw)
        or ntpath.normpath(raw) != raw
        or any(0xD800 <= ord(c) <= 0xDFFF for c in raw)
    ):
        raise HubError(ErrorCode.PATH_UNAVAILABLE)
    return Path("\\\\?\\" + raw)


def shared_read(path: Path) -> BinaryIO:
    if os.name != "nt":
        return path.open("rb")
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    create.restype = wintypes.HANDLE
    handle = create(str(native_read_path(path)), 0x80000000, 7, None, 3, 0x08000000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        close = kernel.CloseHandle
        close.argtypes = (wintypes.HANDLE,)
        close(handle)
        raise
    return os.fdopen(descriptor, "rb")


def observation(info: os.stat_result) -> FileObservation:
    if not stat.S_ISREG(info.st_mode):
        raise HubError(ErrorCode.PATH_UNAVAILABLE)
    return FileObservation(f"{info.st_dev}:{info.st_ino}", info.st_size, info.st_mtime_ns)


class BoundedReader:
    def __init__(self, path: Path, stream: BinaryIO) -> None:
        self.path = path
        self.stream = stream
        self.observation = observation(os.fstat(stream.fileno()))
        self.offset = 0
        self.complete_end = 0
        self.digest = hashlib.sha256()

    def _read(self) -> bytes:
        remaining = self.observation.size - self.offset
        if remaining == 0:
            return b""
        data = self.stream.read(min(remaining, CHUNK_BYTES))
        if not data:
            raise HubError(ErrorCode.SOURCE_UNSTABLE)
        newline = data.rfind(b"\n")
        if newline >= 0:
            self.complete_end = self.offset + newline + 1
        self.offset += len(data)
        self.digest.update(data)
        return data

    async def read(self) -> bytes:
        try:
            return await finish_io(self._read)
        except OSError as exc:
            raise HubError(ErrorCode.SOURCE_UNSTABLE) from exc

    def _finish(self, previous_end: int | None) -> ReadEvidence:
        if self.offset != self.observation.size:
            raise HubError(ErrorCode.SOURCE_UNSTABLE)
        self.stream.seek(0)
        digest = hashlib.sha256()
        complete = hashlib.sha256()
        previous = hashlib.sha256()
        position = 0
        while position < self.observation.size:
            data = self.stream.read(min(CHUNK_BYTES, self.observation.size - position))
            if not data:
                raise HubError(ErrorCode.SOURCE_UNSTABLE)
            digest.update(data)
            complete.update(data[: max(0, self.complete_end - position)])
            if previous_end is not None:
                previous.update(data[: max(0, previous_end - position)])
            position += len(data)
        current = observation(os.fstat(self.stream.fileno()))
        located = observation(native_read_path(self.path).stat())
        if (
            digest.digest() != self.digest.digest()
            or current.file_id != self.observation.file_id
            or located.file_id != current.file_id
            or current.size < self.observation.size
        ):
            raise HubError(ErrorCode.SOURCE_UNSTABLE)
        return ReadEvidence(
            self.observation,
            self.complete_end,
            digest.hexdigest(),
            complete.hexdigest(),
            previous.hexdigest()
            if previous_end is not None and previous_end <= self.observation.size
            else None,
        )

    async def finish(self, previous_end: int | None = None) -> ReadEvidence:
        try:
            return await finish_io(lambda: self._finish(previous_end))
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise HubError(ErrorCode.PATH_UNAVAILABLE) from exc
        except OSError as exc:
            raise HubError(ErrorCode.SOURCE_UNSTABLE) from exc


@asynccontextmanager
async def open_bounded(locator: str) -> AsyncIterator[BoundedReader]:
    path = Path(locator)
    stream: BinaryIO | None = None
    try:
        # Opening is short and read-only. Ownership is established before any cancellable await.
        try:
            stream = shared_read(path)
            reader = BoundedReader(path, stream)
        except OSError as exc:
            raise HubError(ErrorCode.PATH_UNAVAILABLE) from exc
        # Exceptions thrown by the consumer at yield (e.g. disk-full while saving an object)
        # are not source read failures. They must propagate to abort the capture transaction.
        yield reader
    finally:
        if stream is not None:
            stream.close()


async def observe_file(locator: str) -> FileObservation:
    try:
        return await asyncio.to_thread(lambda: observation(native_read_path(Path(locator)).stat()))
    except OSError as exc:
        raise HubError(ErrorCode.PATH_UNAVAILABLE) from exc
