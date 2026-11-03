"""Read-only Windows process/connection facts. Never opens a messaging pipe."""

import ctypes
import os
import socket
import struct
from ctypes import wintypes as w
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from agent_context_hub.domain.errors import ErrorCode, HubError


def unverified() -> HubError:
    return HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED)


def process_sid(pid: int) -> bytes:
    """Compare local users in memory; never emit a token, account name, or SID."""
    if os.name != "nt" or type(pid) is not int or pid <= 0:
        raise unverified()
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    security = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    kernel.OpenProcess.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    security.OpenProcessToken.argtypes = [w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE)]
    security.OpenProcessToken.restype = w.BOOL
    security.GetTokenInformation.argtypes = [
        w.HANDLE,
        w.DWORD,
        ctypes.c_void_p,
        w.DWORD,
        ctypes.POINTER(w.DWORD),
    ]
    security.GetTokenInformation.restype = w.BOOL
    security.GetLengthSid.argtypes = [ctypes.c_void_p]
    security.GetLengthSid.restype = w.DWORD
    process = kernel.OpenProcess(0x1000, False, pid)
    if not process:
        raise unverified()
    token = w.HANDLE()
    try:
        if not security.OpenProcessToken(process, 0x0008, ctypes.byref(token)):
            raise unverified()
        size = w.DWORD()
        security.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
        if not 0 < size.value <= 65536:
            raise unverified()
        buffer = ctypes.create_string_buffer(size.value)
        if not security.GetTokenInformation(token, 1, buffer, size, ctypes.byref(size)):
            raise unverified()
        sid = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0]
        length = security.GetLengthSid(sid)
        if not 0 < length <= 256:
            raise unverified()
        return ctypes.string_at(sid, length)
    finally:
        if token:
            kernel.CloseHandle(token)
        kernel.CloseHandle(process)


@dataclass(frozen=True)
class ProcessInfo:
    pid: int
    started_at: int
    name: str
    version: str | None


def file_version(path: str) -> str | None:
    api = ctypes.WinDLL("version", use_last_error=True)
    api.GetFileVersionInfoSizeW.argtypes = [w.LPCWSTR, ctypes.POINTER(w.DWORD)]
    api.GetFileVersionInfoSizeW.restype = w.DWORD
    api.GetFileVersionInfoW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, ctypes.c_void_p]
    api.GetFileVersionInfoW.restype = w.BOOL
    api.VerQueryValueW.argtypes = [
        ctypes.c_void_p,
        w.LPCWSTR,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(w.UINT),
    ]
    api.VerQueryValueW.restype = w.BOOL
    size = api.GetFileVersionInfoSizeW(path, ctypes.byref(w.DWORD()))
    if not size or size > 1024 * 1024:
        return None
    buffer, pointer, length = ctypes.create_string_buffer(size), ctypes.c_void_p(), w.UINT()
    if (
        not api.GetFileVersionInfoW(path, 0, size, buffer)
        or not api.VerQueryValueW(buffer, "\\", ctypes.byref(pointer), ctypes.byref(length))
        or length.value < 16
    ):
        return None
    values = ctypes.cast(pointer, ctypes.POINTER(w.DWORD))
    if values[0] != 0xFEEF04BD:
        return None
    return ".".join(
        str(v) for v in (values[2] >> 16, values[2] & 65535, values[3] >> 16, values[3] & 65535)
    )


def process_info(pid: int) -> ProcessInfo:
    if os.name != "nt" or type(pid) is not int or not 0 < pid < 2**32:
        raise unverified()
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.OpenProcess.argtypes, api.OpenProcess.restype = [w.DWORD, w.BOOL, w.DWORD], w.HANDLE
    api.CloseHandle.argtypes = [w.HANDLE]
    api.GetProcessTimes.argtypes = [w.HANDLE, *([ctypes.POINTER(w.FILETIME)] * 4)]
    api.GetProcessTimes.restype = w.BOOL
    api.QueryFullProcessImageNameW.argtypes = [w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD)]
    api.QueryFullProcessImageNameW.restype = w.BOOL
    handle = api.OpenProcess(0x1000, False, pid)
    if not handle:
        raise unverified()
    try:
        times = [w.FILETIME() for _ in range(4)]
        size, path = w.DWORD(32768), ctypes.create_unicode_buffer(32768)
        if not api.GetProcessTimes(
            handle, *[ctypes.byref(t) for t in times]
        ) or not api.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size)):
            raise unverified()
        return ProcessInfo(
            pid,
            (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime,
            Path(path.value).name.lower(),
            file_version(path.value),
        )
    finally:
        api.CloseHandle(handle)


def ancestry(pid: int, *, until: Literal["chatgpt.exe"] | None = None) -> tuple[ProcessInfo, ...]:
    if os.name != "nt":
        raise unverified()

    class Entry(ctypes.Structure):
        _fields_ = [
            ("size", w.DWORD),
            ("usage", w.DWORD),
            ("pid", w.DWORD),
            ("heap", ctypes.c_size_t),
            ("module", w.DWORD),
            ("threads", w.DWORD),
            ("parent", w.DWORD),
            ("priority", w.LONG),
            ("flags", w.DWORD),
            ("exe", w.WCHAR * 260),
        ]

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateToolhelp32Snapshot.argtypes, api.CreateToolhelp32Snapshot.restype = (
        [w.DWORD, w.DWORD],
        w.HANDLE,
    )
    api.Process32FirstW.argtypes = [w.HANDLE, ctypes.POINTER(Entry)]
    api.Process32FirstW.restype = w.BOOL
    api.Process32NextW.argtypes, api.Process32NextW.restype = api.Process32FirstW.argtypes, w.BOOL
    api.CloseHandle.argtypes = [w.HANDLE]
    handle = api.CreateToolhelp32Snapshot(2, 0)
    if handle == w.HANDLE(-1).value:
        raise unverified()
    parents: dict[int, int] = {}
    try:
        entry = Entry()
        entry.size = ctypes.sizeof(entry)
        found = api.Process32FirstW(handle, ctypes.byref(entry))
        while found:
            parents[entry.pid] = entry.parent
            found = api.Process32NextW(handle, ctypes.byref(entry))
    finally:
        api.CloseHandle(handle)
    return _walk_ancestry(pid, parents, until=until)


def _walk_ancestry(
    pid: int,
    parents: dict[int, int],
    *,
    until: Literal["chatgpt.exe"] | None = None,
) -> tuple[ProcessInfo, ...]:
    result: list[ProcessInfo] = []
    seen = set()
    while pid in parents and len(result) < 16:
        if pid in seen:
            raise unverified()
        seen.add(pid)
        info = process_info(pid)
        if result and info.started_at > result[-1].started_at:
            raise unverified()  # Parent PID has been reused.
        result.append(info)
        if until is None:
            # Existing callers use the Claude desktop or the first Codex CLI as their boundary.
            if sum(p.name == "claude.exe" for p in result) == 2 or info.name == "codex.exe":
                break
        elif info.name == until:
            break
        pid = parents[pid]
    return tuple(result)


def owner_from_table(raw: bytes, client_port: int, server_port: int) -> int:
    """AF_INET / TCP_TABLE_OWNER_PID_ALL, Windows DWORD layout (ports are network order)."""
    if len(raw) < 4 or not (0 < client_port <= 65535 and 0 < server_port <= 65535):
        raise unverified()
    count = struct.unpack_from("<I", raw)[0]
    if count > 100_000 or len(raw) < 4 + count * 24:
        raise unverified()
    loopback = int.from_bytes(socket.inet_aton("127.0.0.1"), "little")
    owners: set[int] = set()
    for offset in range(4, 4 + count * 24, 24):
        state, local, lport, remote, rport, pid = struct.unpack_from("<6I", raw, offset)
        if (
            state == 5
            and local == remote == loopback
            and socket.ntohs(lport & 65535) == client_port
            and socket.ntohs(rport & 65535) == server_port
            and pid > 0
        ):
            owners.add(pid)
    if len(owners) != 1:
        raise unverified()
    return owners.pop()


def connection_owner(client_port: int, server_port: int) -> int:
    """Bind enrollment to the HTTP connection's OS owner, not a submitted PID."""
    if os.name != "nt":
        raise unverified()
    api = ctypes.WinDLL("iphlpapi", use_last_error=True)
    function = api.GetExtendedTcpTable
    function.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(w.DWORD),
        w.BOOL,
        w.ULONG,
        w.DWORD,
        w.ULONG,
    ]
    function.restype = w.DWORD
    size = w.DWORD()
    if function(None, ctypes.byref(size), False, socket.AF_INET, 5, 0) != 122:
        raise unverified()
    for _ in range(2):  # Only resize a read-only OS snapshot, never repeat an enrollment.
        if not 4 <= size.value <= 4 + 100_000 * 24:
            raise unverified()
        buffer = ctypes.create_string_buffer(size.value)
        code = function(buffer, ctypes.byref(size), False, socket.AF_INET, 5, 0)
        if code == 0:
            return owner_from_table(buffer.raw, client_port, server_port)
        if code != 122:
            break
    raise unverified()
