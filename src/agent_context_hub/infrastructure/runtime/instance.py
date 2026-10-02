import os
from types import TracebackType
from typing import BinaryIO

from agent_context_hub.domain.errors import ErrorCode, HubError

from .paths import StoreLayout


class StoreInstance:
    """An OS-held byte lock; the lock file is never unlinked, avoiding inode races."""

    def __init__(self, layout: StoreLayout) -> None:
        self.path = layout.child("service.lock")
        self._file: BinaryIO | None = None

    def __enter__(self) -> StoreInstance:
        output = self.path.open("a+b")
        try:
            if output.seek(0, os.SEEK_END) == 0:
                output.write(b"\0")
                output.flush()
            output.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(output.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                output.close()
                raise HubError(ErrorCode.CONFIGURATION)
        except OSError as exc:
            output.close()
            raise HubError(ErrorCode.ALREADY_RUNNING) from exc
        self._file = output
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self._file is not None:
            output = self._file
            self._file = None
            try:
                import msvcrt

                output.seek(0)
                msvcrt.locking(output.fileno(), msvcrt.LK_UNLCK, 1)
            finally:
                output.close()
