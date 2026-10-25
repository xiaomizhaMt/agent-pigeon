"""Conservative local restart evidence; no process commands, credentials or native writes."""

import ctypes
import math
import os
from ctypes import wintypes as w

from agent_context_hub.domain.message_routes import RouteError

from .codex_host import image_path
from .windows_process import ProcessInfo, process_info, process_sid

FILETIME_EPOCH = 116444736000000000


def codex_pids() -> tuple[int, ...]:
    """Include orphan/other-window Codex processes; missing one is not restart proof."""
    if os.name != "nt":
        raise RouteError("process_inventory_unavailable")

    class Entry(ctypes.Structure):
        _fields_ = [
            ("size", w.DWORD), ("usage", w.DWORD), ("pid", w.DWORD),
            ("heap", ctypes.c_size_t), ("module", w.DWORD), ("threads", w.DWORD),
            ("parent", w.DWORD), ("priority", w.LONG), ("flags", w.DWORD),
            ("exe", w.WCHAR * 260),
        ]

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateToolhelp32Snapshot.argtypes = [w.DWORD, w.DWORD]
    api.CreateToolhelp32Snapshot.restype = w.HANDLE
    for name in ("Process32FirstW", "Process32NextW"):
        getattr(api, name).argtypes = [w.HANDLE, ctypes.POINTER(Entry)]
        getattr(api, name).restype = w.BOOL
    api.CloseHandle.argtypes = [w.HANDLE]
    handle = api.CreateToolhelp32Snapshot(2, 0)
    if handle == w.HANDLE(-1).value:
        raise RouteError("process_inventory_unavailable")
    pids: list[int] = []
    try:
        entry = Entry()
        entry.size = ctypes.sizeof(Entry)
        count = 0
        more = api.Process32FirstW(handle, ctypes.byref(entry))
        while more:
            count += 1
            if count > 100000 or len(pids) > 128:
                raise RouteError("process_inventory_unavailable")
            if entry.exe.casefold() == "codex.exe":
                pids.append(entry.pid)
            more = api.Process32NextW(handle, ctypes.byref(entry))
        if ctypes.get_last_error() not in (0, 18):  # ERROR_NO_MORE_FILES
            raise RouteError("process_inventory_unavailable")
    finally:
        api.CloseHandle(handle)
    return tuple(sorted(pids))


def processes_started_after(owner: ProcessInfo, cli_path: str, turn_started_at: float) -> bool:
    """Both the verified router and every observable Codex backend must be newer."""
    if not math.isfinite(turn_started_at) or turn_started_at <= 0:
        return False
    # Native log timestamps are milliseconds; keep a one-second boundary margin.
    cutoff = FILETIME_EPOCH + int((turn_started_at + 1) * 10_000_000)
    if owner.started_at <= cutoff:
        return False
    try:
        if process_info(owner.pid) != owner:
            return False
        pids = codex_pids()
        if not pids:
            return False
        user = process_sid(os.getpid())
        observed = []
        for pid in pids:
            value = process_info(pid)
            if (
                value.name != "codex.exe" or value.started_at <= cutoff
                or process_sid(pid) != user
                or os.path.normcase(image_path(pid)) != os.path.normcase(cli_path)
            ):
                return False
            observed.append(value)
        return (
            codex_pids() == pids and process_info(owner.pid) == owner
            and all(process_info(value.pid) == value for value in observed)
        )
    except Exception:
        return False
