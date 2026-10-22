"""A recoverable process-owned lock, never an everlasting cleanup claim."""

import os
from types import TracebackType
from typing import BinaryIO

from agent_context_hub.domain.message_routes import RouteError

from .lifecycle_files import plain
from .paths import StoreLayout


class InstallationLock:
    def __init__(self, layout: StoreLayout) -> None:
        self.path = layout.child("b-install.lock")
        self.stream: BinaryIO | None = None

    def __enter__(self) -> InstallationLock:
        import msvcrt

        stream = plain(self.path).open("a+b")
        try:
            if stream.seek(0, os.SEEK_END) == 0:
                stream.write(b"\0")
                stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            stream.close()
            raise RouteError("installation_busy") from None
        self.stream = stream
        return self

    def __exit__(
        self, typ: type[BaseException] | None, value: BaseException | None, tb: TracebackType | None
    ) -> None:
        import msvcrt

        if self.stream is not None:
            try:
                self.stream.seek(0)
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_UNLCK, 1)
            finally:
                self.stream.close()
