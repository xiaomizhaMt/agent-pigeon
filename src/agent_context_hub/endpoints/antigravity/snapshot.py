"""Read checkpointed Antigravity data without creating SQLite sidecar files."""

import ctypes
import os
import sqlite3
import stat
import time
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

from agent_context_hub.domain.errors import ErrorCode, HubError


@contextmanager
def _pinned(path: Path, *, shared: bool = False) -> Iterator[int]:
    """Open an existing local file. Shared handles are for verified WAL copies only."""
    if os.name != "nt":
        raise HubError(ErrorCode.PATH_UNAVAILABLE)
    import msvcrt
    from ctypes import wintypes as w

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE]
    create.restype = w.HANDLE
    # Read access, open existing only. Do not follow a reparse point.
    handle = create(str(path), 0x80000000, 7 if shared else 1, None, 3, 0x00200000, None)
    if handle in (None, w.HANDLE(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(w.HANDLE(handle))
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or not os.path.samestat(st, path.stat()):
            raise HubError(ErrorCode.SOURCE_UNSTABLE)
        yield fd
    finally:
        os.close(fd)


@contextmanager
def snapshot(path: Path) -> Iterator[sqlite3.Connection]:
    """Use immutable mode *only* while writes/replacement are excluded by Windows.

    An existing writer makes the open fail. A new SQLite writer must acquire the
    main file for writing, which it cannot do during this short section. Never
    ignore WAL frames or hot journals. Do not call SQLite until the guard is held.
    """
    if (
        not path.is_absolute()
        or path.drive.startswith("\\\\")
        or any(p.is_symlink() or p.is_junction() for p in (path, *path.parents))
    ):
        raise HubError(ErrorCode.PATH_UNAVAILABLE)
    try:
        with ExitStack() as stack:
            main = stack.enter_context(_pinned(path))
            if os.read(main, 16) != b"SQLite format 3\x00":
                raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
            for suffix in ("-journal", "-wal", "-shm"):
                other = path.with_name(path.name + suffix)
                try:
                    meta = other.lstat()
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(meta.st_mode) or other.is_symlink():
                    raise HubError(ErrorCode.SOURCE_UNSTABLE)
                fd = stack.enter_context(_pinned(other))
                size = os.fstat(fd).st_size
                if suffix == "-journal" or suffix == "-wal" and size not in (0, 32):
                    raise HubError(ErrorCode.SOURCE_UNSTABLE)
            db = stack.enter_context(
                closing(
                    sqlite3.connect(
                        path.as_uri() + "?mode=ro&immutable=1",
                        uri=True,
                        timeout=0,
                        isolation_level=None,
                        cached_statements=0,
                    )
                )
            )
            configure(db)
            yield db
            if not os.path.samestat(os.fstat(main), path.stat()):
                raise HubError(ErrorCode.SOURCE_UNSTABLE)
    except FileNotFoundError as exc:
        raise HubError(ErrorCode.PATH_UNAVAILABLE) from exc
    except (sqlite3.Error, OSError) as exc:
        raise HubError(ErrorCode.SOURCE_UNSTABLE) from exc


def configure(db: sqlite3.Connection) -> None:
    db.row_factory = sqlite3.Row
    db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 8 * 1024 * 1024)
    db.execute("PRAGMA query_only=ON")
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA temp_store=MEMORY")
    deadline = time.monotonic() + 0.4
    db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
    db.execute("BEGIN")
