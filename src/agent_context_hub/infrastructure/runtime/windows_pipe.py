"""Local Windows named-pipe I/O shared by both native routes."""

import ctypes
import os
import time
from ctypes import wintypes as w


class WindowsMessagePipe:
    def __init__(self, address: str) -> None:
        if os.name != "nt" or not address.startswith("\\\\.\\pipe\\"):
            raise OSError("local_pipe_required")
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
        api.WriteFile.argtypes = [
            w.HANDLE,
            ctypes.c_void_p,
            w.DWORD,
            ctypes.POINTER(w.DWORD),
            ctypes.c_void_p,
        ]
        api.WriteFile.restype = w.BOOL
        api.PeekNamedPipe.argtypes = [
            w.HANDLE,
            ctypes.c_void_p,
            w.DWORD,
            ctypes.c_void_p,
            ctypes.POINTER(w.DWORD),
            ctypes.c_void_p,
        ]
        api.PeekNamedPipe.restype = w.BOOL
        api.CloseHandle.argtypes = [w.HANDLE]
        api.CloseHandle.restype = w.BOOL
        self.api = api
        self.handle = api.CreateFileW(address, 0xC0000000, 0, None, 3, 0, None)
        if self.handle == w.HANDLE(-1).value:
            raise OSError("pipe_open_failed")

    def write(self, raw: bytes) -> None:
        buffer, written = ctypes.create_string_buffer(raw), w.DWORD()
        if not self.api.WriteFile(
            self.handle, buffer, len(raw), ctypes.byref(written), None
        ) or written.value != len(raw):
            raise OSError("pipe_write_failed")

    def auth_open(self) -> bool:
        # Only check that the peer hasn't closed after auth; never read/retain a possible echo.
        time.sleep(0.15)
        available = w.DWORD()
        return bool(
            self.api.PeekNamedPipe(self.handle, None, 0, None, ctypes.byref(available), None)
        )

    def close(self) -> None:
        self.api.CloseHandle(self.handle)
