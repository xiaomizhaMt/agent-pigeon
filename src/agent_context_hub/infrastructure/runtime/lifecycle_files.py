"""Only owned configuration fields; compare-and-write with durable rollback evidence."""

import ctypes
import hashlib
import json
import os
import tomllib
from ctypes import wintypes as w
from pathlib import Path
from typing import Any

from agent_context_hub.domain.message_routes import RouteError

NAME = "agent_context_hub_b"


def sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def plain(path: Path) -> Path:
    if not path.is_absolute() or any(
        p.is_symlink() or p.is_junction() for p in (path, *path.parents)
    ):
        raise RouteError("configuration_path_unverified")
    return path


def raw_file(path: Path) -> bytes | None:
    plain(path)
    if not path.exists():
        return None
    with path.open("rb") as stream:
        value = stream.read(4 * 1024 * 1024 + 1)
    if len(value) > 4 * 1024 * 1024:
        raise RouteError("configuration_limit")
    return value


def json_doc(raw: bytes | None) -> dict[str, Any]:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise RouteError("duplicate_configuration_key")
            result[key] = value
        return result

    value = json.loads((raw or b"{}").decode("utf-8-sig"), object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise RouteError("configuration")
    return value


def own_entry(raw: bytes | None, endpoint: str, project: str, scope: str) -> object:
    if endpoint == "codex":
        return tomllib.loads((raw or b"").decode("utf-8-sig")).get("mcp_servers", {}).get(NAME)
    doc = json_doc(raw)
    if scope == "local":
        doc = doc.get("projects", {}).get(project, {})
    return doc.get("mcpServers", {}).get(NAME)


def transform_client(
    raw: bytes | None,
    endpoint: str,
    entry: dict[str, object],
    project: str,
    scope: str = "user",
    *,
    remove: bool = False,
) -> bytes:
    existing = own_entry(raw, endpoint, project, scope)
    if existing is not None and existing != entry:
        raise RouteError("owned_entry_changed")
    if endpoint == "codex":
        snippet = (
            f"# BEGIN {NAME}\n[mcp_servers.{NAME}]\n"
            f"command = {json.dumps(entry['command'])}\nargs = {json.dumps(entry['args'])}\n"
            f"# END {NAME}\n"
        ).encode()
        before = raw or b""
        if not remove and existing is not None:
            return before
        if remove:
            if existing is None:
                return before
            if before.count(snippet) != 1:
                raise RouteError("owned_entry_changed")
            after = before.replace(snippet, b"", 1)
        else:
            after = (
                before + (b"" if not before or before.endswith(b"\n") else b"\n") + b"\n" + snippet
            )
        left = tomllib.loads(before.decode("utf-8-sig"))
        right = tomllib.loads(after.decode("utf-8-sig"))
        for doc in (left, right):
            servers = dict(doc.get("mcp_servers", {}))
            servers.pop(NAME, None)
            if servers:
                doc["mcp_servers"] = servers
            else:
                doc.pop("mcp_servers", None)
        if left != right:
            raise RouteError("unrelated_configuration_changed")
        return after
    doc = json_doc(raw)
    target = doc
    if scope == "local":
        target = doc.setdefault("projects", {}).setdefault(project, {})
    servers = target.setdefault("mcpServers", {})
    if remove:
        servers.pop(NAME, None)
    else:
        servers[NAME] = entry
    return (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode()


def compare_write(path: Path, before: bytes | None, after: bytes, backup: Path) -> None:
    plain(path)
    plain(backup)
    if before is None:
        # An exclusive create never replaces a file introduced after the preview.
        with path.open("xb") as stream:
            stream.write(after)
            stream.flush()
            os.fsync(stream.fileno())
        return
    if os.name != "nt":
        raise RouteError("unsupported_platform")
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateFileW.argtypes = [
        w.LPCWSTR,
        w.DWORD,
        w.DWORD,
        ctypes.c_void_p,
        w.DWORD,
        w.DWORD,
        w.HANDLE,
    ]
    api.CreateFileW.restype = w.HANDLE
    for name in ("ReadFile", "WriteFile"):
        getattr(api, name).argtypes = [
            w.HANDLE,
            ctypes.c_void_p,
            w.DWORD,
            ctypes.POINTER(w.DWORD),
            ctypes.c_void_p,
        ]
        getattr(api, name).restype = w.BOOL
    api.SetFilePointerEx.argtypes = [
        w.HANDLE,
        ctypes.c_longlong,
        ctypes.POINTER(ctypes.c_longlong),
        w.DWORD,
    ]
    for name in ("SetEndOfFile", "FlushFileBuffers", "CloseHandle"):
        getattr(api, name).argtypes = [w.HANDLE]
    handle = api.CreateFileW(str(path), 0xC0000000, 0, None, 3, 0, None)
    if handle == w.HANDLE(-1).value:
        raise RouteError("configuration_busy")
    try:
        buffer, count = ctypes.create_string_buffer(4 * 1024 * 1024 + 1), w.DWORD()
        if not api.ReadFile(handle, buffer, len(buffer), ctypes.byref(count), None):
            raise RouteError("configuration_read_failed")
        if buffer.raw[: count.value] != before:
            raise RouteError("concurrent_configuration_change")
        if backup.exists():
            if backup.read_bytes() != before:
                raise RouteError("backup_conflict")
        else:
            with backup.open("xb") as out:
                out.write(before)
                out.flush()
                os.fsync(out.fileno())
        if not api.SetFilePointerEx(handle, 0, None, 0):
            raise RouteError("configuration_seek_failed")
        data = ctypes.create_string_buffer(after)
        if not api.WriteFile(
            handle, data, len(after), ctypes.byref(count), None
        ) or count.value != len(after):
            raise RouteError("configuration_write_interrupted")
        if not api.SetEndOfFile(handle) or not api.FlushFileBuffers(handle):
            raise RouteError("configuration_flush_failed")
    finally:
        api.CloseHandle(handle)
