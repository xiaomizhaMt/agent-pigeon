"""Private WAL replay for the local summary or one selected conversation."""

import hashlib
import os
import sqlite3
import stat
import struct
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager, nullcontext
from pathlib import Path

from agent_context_hub.domain.errors import ErrorCode, HubError

from .snapshot import _pinned, configure

MAX_PAIR = 512 * 1024 * 1024


def _stable(ok: bool) -> None:
    if not ok:
        raise HubError(ErrorCode.SOURCE_UNSTABLE)


def _index(fd: int) -> bytes:
    # sqlite.org/walformat.html: two identical, initialized 48-byte WalIndexHdrs.
    # The reader marks and lock bytes are deliberately outside this range.
    os.lseek(fd, 0, os.SEEK_SET)
    h = os.read(fd, 96)
    _stable(len(h) == 96 and h[:48] == h[48:] and h[12] == 1)
    _stable(struct.unpack_from("<I", h)[0] == 3007000)
    return h[:48]


def _copy_digest(fd: int, size: int, dest: Path | None) -> bytes:
    digest = hashlib.sha256()
    os.lseek(fd, 0, os.SEEK_SET)
    with dest.open("xb") if dest is not None else nullcontext() as out:
        remaining = size
        while remaining:
            chunk = os.read(fd, min(remaining, 1024 * 1024))
            if not chunk:
                raise HubError(ErrorCode.SOURCE_UNSTABLE)
            if out is not None:
                out.write(chunk)
            digest.update(chunk)
            remaining -= len(chunk)
    return digest.digest()


def _state(fd: int, path: Path) -> tuple[int, int, int, int]:
    item = os.fstat(fd)
    _stable(
        stat.S_ISREG(item.st_mode)
        and item.st_nlink == 1
        and not path.is_symlink()
        and os.path.samestat(item, path.stat())
    )
    return item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns


def _capture(path: Path, dest: Path) -> bytes:
    """Observe one stable WAL generation or discard the entire private pair."""
    journal = Path(str(path) + "-journal")
    originals = (path, Path(str(path) + "-wal"), Path(str(path) + "-shm"))
    with ExitStack() as stack:
        _stable(not journal.exists())
        files = [stack.enter_context(_pinned(item, shared=True)) for item in originals]
        before = [_state(fd, f) for fd, f in zip(files, originals, strict=True)]
        db, wal, shm = files
        _stable(before[0][2] >= 100 and before[1][2] >= 32 and before[2][2] >= 32768)
        if before[0][2] + before[1][2] > MAX_PAIR:
            raise HubError(ErrorCode.SNAPSHOT_LIMIT)
        index = _index(shm)
        _stable(struct.unpack_from("<I", index, 16)[0] > 0)
        _stable(os.read(db, 16) == b"SQLite format 3\x00")
        native = _copy_digest(db, before[0][2], dest)
        log = _copy_digest(wal, before[1][2], Path(str(dest) + "-wal"))
        _stable(index == _index(shm))
        _stable(log == _copy_digest(wal, before[1][2], None))
        _stable(native == _copy_digest(db, before[0][2], None))
        _stable(index == _index(shm) and not journal.exists())
        _stable(before == [_state(fd, f) for fd, f in zip(files, originals, strict=True)])
        return index


def _checkpoint_copy(path: Path, dest: Path) -> None:
    """Active WAL with no frames. Accept only a stable, completely checkpointed image."""
    journal = Path(str(path) + "-journal")
    wal = Path(str(path) + "-wal")
    shm = Path(str(path) + "-shm")
    with _pinned(path, shared=True) as main, _pinned(wal, shared=True) as log:
        before = _state(main, path), _state(log, wal)
        size, wal_size = before[0][2], before[1][2]
        _stable(size >= 100 and wal_size in (0, 32) and not journal.exists())
        if size > MAX_PAIR:
            raise HubError(ErrorCode.SNAPSHOT_LIMIT)
        _stable(os.read(main, 20)[18:20] == b"\x02\x02")
        with _pinned(shm, shared=True) as index:
            identity = _state(index, shm)
            header = _index(index)
            _stable(struct.unpack_from("<I", header, 16)[0] == 0)
            prefix = _copy_digest(log, wal_size, None)
            content = _copy_digest(main, size, dest)
            _stable(content == _copy_digest(main, size, None))
            _stable(prefix == _copy_digest(log, wal_size, None))
            _stable(identity == _state(index, shm) and header == _index(index))
            _stable(before == (_state(main, path), _state(log, wal)) and not journal.exists())


@contextmanager
def conversation_snapshot(path: Path, key: str | None) -> Iterator[sqlite3.Connection]:
    """SQLite replays the WAL in a private directory; it owns all frame validation."""
    from .snapshot import snapshot

    if (
        os.name != "nt"
        or not path.is_absolute()
        or path.drive.startswith("\\\\")
        or (key is None and (
            path.name != "conversation_summaries.db" or path.parent.name != "antigravity"
        ))
        or (key is not None and (path.name != key + ".db" or path.parent.name != "conversations"))
        or any(p.is_symlink() or p.is_junction() for p in (path, *path.parents))
    ):
        raise HubError(ErrorCode.PATH_UNAVAILABLE)
    try:
        if key is not None and str(uuid.UUID(key)) != key:
            raise HubError(ErrorCode.PATH_UNAVAILABLE)
        wal = Path(str(path) + "-wal")
        if not wal.exists():
            with snapshot(path) as db:
                yield db
            return
        private = Path(os.environ["LOCALAPPDATA"]) / "AgentPigeon" / "snapshots"
        if (
            not private.is_absolute()
            or private.resolve() != private
            or private.resolve().is_relative_to(path.parents[1])
        ):
            raise HubError(ErrorCode.PATH_UNAVAILABLE)
        private.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="conversation-", dir=private) as folder:
            dest = Path(folder) / "view.db"
            if wal.stat().st_size <= 32:
                _checkpoint_copy(path, dest)
                with snapshot(dest) as db:
                    yield db
                return
            source = _capture(path, dest)
            with closing(
                sqlite3.connect(
                    dest.as_uri() + "?mode=ro",
                    uri=True,
                    timeout=0,
                    isolation_level=None,
                    cached_statements=0,
                )
            ) as db:
                configure(db)
                pages = db.execute("PRAGMA page_count").fetchone()[0]
                with Path(str(dest) + "-shm").open("rb") as stream:
                    actual = _index(stream.fileno())
                # Skip SQLite's process-local change counter and index checksum.
                # Require identical page size, commit frame, page count, frame hash and salts.
                _stable(actual[12:40] == source[12:40])
                _stable(pages == struct.unpack_from("<I", source, 20)[0])
                yield db
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise HubError(ErrorCode.SOURCE_UNSTABLE) from exc
