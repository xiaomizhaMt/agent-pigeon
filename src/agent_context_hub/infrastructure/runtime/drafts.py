"""Local draft retention shared by both hooks and the offline CLI."""

import ctypes
import json
import math
import os
import re
import stat
import time
import uuid
from collections.abc import Generator
from ctypes import wintypes
from pathlib import Path

from agent_context_hub.domain.errors import ErrorCode, HubError

from .files import atomic_write, json_bytes
from .instance import StoreInstance
from .paths import StoreLayout

DRAFT_SECONDS = 30 * 86400
_ID = re.compile(r"[0-9a-f]{32}\Z")
_POLICY = {
    "format_version": 1,
    "draft_seconds": DRAFT_SECONDS,
    "observation_seconds": 7 * 86400,
    "authorization_expired_seconds": 7 * 86400,
}


def _plain(path: Path, *, directory: bool = False) -> os.stat_result:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise ValueError("reparse_point")
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("not_directory")
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("not_owned_file")
    return info


def _policy(layout: StoreLayout) -> int:
    _plain(layout.root, directory=True)
    path = layout.child("retention.json")
    try:
        _plain(path)
    except FileNotFoundError:
        try:
            with path.open("xb") as output:
                output.write(json_bytes(_POLICY))
                output.flush()
                os.fsync(output.fileno())
        except FileExistsError:
            pass
    if _plain(path).st_size > 4096:
        raise ValueError("retention_policy_size")
    value = json.loads(path.read_text(encoding="utf-8"))
    if value != _POLICY or any(type(value[k]) is not int for k in _POLICY):
        raise ValueError("retention_policy")
    return DRAFT_SECONDS


def validate_policy(layout: StoreLayout) -> None:
    _policy(layout)


def _record(path: Path) -> tuple[dict[str, object], os.stat_result]:
    before = _plain(path)
    if before.st_size > 20 * 1024 * 1024:
        raise ValueError("draft_size")
    value = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(value, dict)
        or type(value.get("format_version")) is not int
        or value["format_version"] not in (1, 2)
        or value.get("draft_id") != path.stem
        or not isinstance(value.get("prompt"), str)
    ):
        raise ValueError("draft_format")
    after = _plain(path)
    if (before.st_ino, before.st_size, before.st_mtime_ns) != (
        after.st_ino,
        after.st_size,
        after.st_mtime_ns,
    ):
        raise ValueError("draft_changed")
    return value, after


def _timestamp(value: object) -> float | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except OverflowError:
        return None
    return result if math.isfinite(result) and result >= 0 else None


class _FindData(ctypes.Structure):
    _fields_ = [
        ("attributes", wintypes.DWORD),
        ("creation", wintypes.FILETIME),
        ("access", wintypes.FILETIME),
        ("write", wintypes.FILETIME),
        ("size_high", wintypes.DWORD),
        ("size_low", wintypes.DWORD),
        ("reserved0", wintypes.DWORD),
        ("reserved1", wintypes.DWORD),
        ("name", wintypes.WCHAR * 260),
        ("short_name", wintypes.WCHAR * 14),
    ]


def _matching(directory: Path, prefix: str) -> Generator[Path]:
    # Windows performs the prefix filtering. A cleanup does not enumerate a huge
    # flat directory in Python just to inspect one bounded prefix bucket.
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    first, following, close = api.FindFirstFileW, api.FindNextFileW, api.FindClose
    first.argtypes, first.restype = (wintypes.LPCWSTR, ctypes.POINTER(_FindData)), wintypes.HANDLE
    following.argtypes, following.restype = (
        (wintypes.HANDLE, ctypes.POINTER(_FindData)),
        wintypes.BOOL,
    )
    close.argtypes, close.restype = (wintypes.HANDLE,), wintypes.BOOL
    found = _FindData()
    handle = first(str(directory / (prefix + "*.json")), ctypes.byref(found))
    if handle == ctypes.c_void_p(-1).value:
        if ctypes.get_last_error() in (2, 18):
            return
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        while True:
            if _ID.fullmatch(Path(found.name).stem) and found.name.endswith(".json"):
                yield directory / found.name
            if not following(handle, ctypes.byref(found)):
                if ctypes.get_last_error() != 18:
                    raise ctypes.WinError(ctypes.get_last_error())
                return
    finally:
        close(handle)


def _log(layout: StoreLayout, event: str) -> None:
    try:
        path = layout.child("logs", "retention.jsonl")
        _plain(path.parent, directory=True)
        if path.exists():
            _plain(path)
        with path.open("ab") as output:
            output.write(json_bytes({"event": event}))
    except OSError, ValueError, HubError:
        pass


def cleanup(
    layout: StoreLayout, *, now: float | None = None, budget: float = 0.15, limit: int = 64
) -> dict[str, int]:
    counts = {"deleted": 0, "unavailable": 0}
    instant = time.time() if now is None else now
    try:
        seconds = _policy(layout)
        directory = layout.child("drafts")
        _plain(directory, directory=True)
        lock = StoreInstance(layout)
        lock.path = layout.child("retention.lock")
        if lock.path.exists():
            _plain(lock.path)
        with lock:
            path = layout.child("retention-maintenance.json")
            checkpoint: dict[str, object] = {
                "format_version": 1,
                "last_seen": instant,
                "last_cleaned": 0,
                "prefixes": list("0123456789abcdef"),
            }
            if path.exists():
                _plain(path)
                checkpoint = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(checkpoint, dict):
                raise ValueError("retention_checkpoint")
            prefixes = checkpoint.get("prefixes")
            seen = _timestamp(checkpoint.get("last_seen"))
            cleaned = _timestamp(checkpoint.get("last_cleaned"))
            if (
                checkpoint.get("format_version") != 1
                or seen is None
                or cleaned is None
                or not isinstance(prefixes, list)
                or not prefixes
                or len(prefixes) > 65536
                or any(
                    not isinstance(p, str) or not re.fullmatch(r"[0-9a-f]{1,32}", p)
                    for p in prefixes
                )
                or _timestamp(instant) is None
            ):
                raise ValueError("retention_checkpoint")
            if instant < seen:
                return counts
            checkpoint["last_seen"] = instant
            if instant - cleaned < 60:
                atomic_write(layout, path, json_bytes(checkpoint))
                return counts
            deadline, visited, buckets = time.monotonic() + budget, 0, len(prefixes)
            while prefixes and buckets and visited < limit and time.monotonic() < deadline:
                prefix = prefixes.pop(0)
                buckets -= 1
                exhausted = True
                iterator = _matching(directory, prefix)
                try:
                    for candidate in iterator:
                        if visited >= limit or time.monotonic() >= deadline:
                            exhausted = False
                            break
                        visited += 1
                        try:
                            record, signature = _record(candidate)
                            at = _timestamp(record.get("saved_at"))
                            if at is None or at > instant or instant - at < seconds:
                                continue
                            current = _plain(candidate)
                            if (signature.st_ino, signature.st_size, signature.st_mtime_ns) != (
                                current.st_ino,
                                current.st_size,
                                current.st_mtime_ns,
                            ):
                                raise ValueError("draft_changed")
                            candidate.unlink()
                            counts["deleted"] += 1
                        except OSError, ValueError, TypeError, HubError:
                            counts["unavailable"] += 1
                finally:
                    iterator.close()
                if not exhausted and len(prefix) < 32:
                    prefixes.extend(prefix + digit for digit in "0123456789abcdef")
                else:
                    prefixes.append(prefix)
            checkpoint["last_cleaned"] = instant
            atomic_write(layout, path, json_bytes(checkpoint))
    except Exception as exc:
        if not isinstance(exc, HubError) or exc.code != ErrorCode.ALREADY_RUNNING:
            _log(layout, "draft_retention_failed")
    return counts


def save(
    layout: StoreLayout,
    prompt: str,
    reason: str,
    *,
    endpoint: str = "unknown",
    scope_id: str | None = None,
) -> tuple[str, float | None]:
    directory = layout.child("drafts")
    directory.mkdir(exist_ok=True)
    layout.child("tmp").mkdir(exist_ok=True)
    _plain(directory, directory=True)
    _plain(layout.child("tmp"), directory=True)
    identifier, now = uuid.uuid4().hex, time.time()
    atomic_write(
        layout,
        layout.child("drafts", identifier + ".json"),
        json_bytes(
            {
                "format_version": 2,
                "draft_id": identifier,
                "prompt": prompt,
                "saved_at": now,
                "reason": reason,
                "endpoint": endpoint,
                "scope_id": scope_id,
            }
        ),
    )
    expiry = None
    try:
        expiry = now + _policy(layout)
    except OSError, ValueError, TypeError, HubError:
        _log(layout, "draft_retention_policy_unavailable")
    cleanup(layout, now=now)
    return identifier, expiry


def listing(layout: StoreLayout) -> list[dict[str, object]]:
    cleanup(layout)
    try:
        directory = layout.child("drafts")
        _plain(directory, directory=True)
    except FileNotFoundError:
        return []
    try:
        seconds: int | None = _policy(layout)
    except OSError, ValueError, TypeError, HubError:
        seconds = None
    result: list[dict[str, object]] = []
    for path in sorted(directory.iterdir(), reverse=True):
        if not _ID.fullmatch(path.stem) or path.suffix != ".json":
            continue
        try:
            fields, _ = _record(path)
            at = _timestamp(fields.get("saved_at"))
            result.append(
                {
                    "draft_id": path.stem,
                    "saved_at": fields.get("saved_at"),
                    "expires_at": at + seconds if at is not None and seconds is not None else None,
                    "retention_status": "known" if seconds is not None else "unavailable",
                    "reason": fields.get("reason"),
                    "status": "saved",
                }
            )
        except OSError, ValueError, TypeError, HubError:
            result.append({"draft_id": path.stem, "status": "unavailable"})
    return result


def read(layout: StoreLayout, identifier: str) -> dict[str, object]:
    if not _ID.fullmatch(identifier):
        raise HubError(ErrorCode.INVALID_INPUT)
    try:
        _plain(layout.child("drafts"), directory=True)
        value, _ = _record(layout.child("drafts", identifier + ".json"))
        return {"draft_id": identifier, "prompt": value["prompt"], "input_submitted": False}
    except FileNotFoundError as exc:
        raise HubError(ErrorCode.DRAFT_NOT_FOUND) from exc
    except (OSError, ValueError, TypeError, HubError) as exc:
        raise HubError(ErrorCode.STORAGE_UNAVAILABLE) from exc
