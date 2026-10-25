"""Read-only profile checks and a bounded, independent Desktop IPC child client."""

import ctypes
import hashlib
import json
import os
import struct
from ctypes import wintypes as w
from pathlib import Path

from agent_context_hub.domain.message_routes import RouteError

from .claude_message_worker import WindowsMessagePipe
from .route_profiles import RouteProfiles
from .windows_process import file_version, process_info, process_sid


def image_path(pid: int) -> str:
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    api.OpenProcess.restype = w.HANDLE
    api.QueryFullProcessImageNameW.argtypes = [w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD)]
    api.QueryFullProcessImageNameW.restype = w.BOOL
    api.CloseHandle.argtypes = [w.HANDLE]
    handle = api.OpenProcess(0x1000, False, pid)
    if not handle:
        raise RouteError("native_host_unverified")
    try:
        size = w.DWORD(32768)
        buffer = ctypes.create_unicode_buffer(size.value)
        if not api.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            raise RouteError("native_host_unverified")
        return buffer.value
    finally:
        api.CloseHandle(handle)


def verify_profile(profile: RouteProfiles) -> None:
    if (
        os.name != "nt"
        or not profile.codex_qualified
        or not profile.codex_desktop_path
        or not profile.codex_desktop_version
        or not profile.codex_module_hashes
    ):
        raise RouteError("native_route_unverified")
    exe = Path(profile.codex_desktop_path)
    if file_version(str(exe)) != profile.codex_desktop_version:
        raise RouteError("native_route_unverified")
    archive = exe.parent / "resources/app.asar"
    try:
        with archive.open("rb") as stream:
            _, header_size, _, length = struct.unpack("<4I", stream.read(16))
            if length > 32 * 1024 * 1024:
                raise ValueError("header")
            header = json.loads(stream.read(length))
            for name, expected in profile.codex_module_hashes:
                item = header
                for part in name.split("/"):
                    if part in ("", ".", ".."):
                        raise ValueError("entry")
                    item = item["files"][part]
                if not 0 < item["size"] <= 16 * 1024 * 1024:
                    raise ValueError("size")
                stream.seek(8 + header_size + int(item["offset"]))
                if hashlib.sha256(stream.read(item["size"])).hexdigest() != expected:
                    raise ValueError("hash")
    except OSError, ValueError, KeyError, TypeError, struct.error:
        raise RouteError("native_route_unverified") from None


class DesktopPipe(WindowsMessagePipe):
    def __init__(self, profile: RouteProfiles) -> None:
        verify_profile(profile)
        self.profile = profile
        # This is the installed client's public local IPC router name, not a session secret.
        super().__init__(r"\\.\pipe\codex-ipc")
        self.api.GetNamedPipeServerProcessId.argtypes = [w.HANDLE, ctypes.POINTER(w.ULONG)]
        self.api.GetNamedPipeServerProcessId.restype = w.BOOL
        self.api.ReadFile.argtypes = [
            w.HANDLE,
            ctypes.c_void_p,
            w.DWORD,
            ctypes.POINTER(w.DWORD),
            ctypes.c_void_p,
        ]
        self.api.ReadFile.restype = w.BOOL
        try:
            owner = w.ULONG()
            if not self.api.GetNamedPipeServerProcessId(self.handle, ctypes.byref(owner)):
                raise RouteError("native_host_unverified")
            self.owner = process_info(owner.value)
            if process_sid(owner.value) != process_sid(os.getpid()):
                raise RouteError("native_host_unverified")
            if os.path.normcase(image_path(owner.value)) != os.path.normcase(
                profile.codex_desktop_path or ""
            ):
                raise RouteError("native_host_unverified")
        except BaseException:
            self.close()
            raise

    def read(self, length: int) -> bytes:
        if not 0 < length <= 1024 * 1024:
            raise RouteError("native_frame_limit")
        result = bytearray()
        while len(result) < length:
            buffer = ctypes.create_string_buffer(length - len(result))
            count = w.DWORD()
            if not self.api.ReadFile(self.handle, buffer, len(buffer), ctypes.byref(count), None):
                raise RouteError("native_connection_closed")
            if count.value == 0:
                raise RouteError("native_connection_closed")
            result.extend(buffer.raw[: count.value])
        return bytes(result)

    def verify_generation(self) -> None:
        if process_info(self.owner.pid) != self.owner:
            raise RouteError("native_host_changed")

    def ended_by_restart(self, turn_started_at: float) -> bool:
        from .codex_epoch import processes_started_after
        from .compatibility import read_document, verify_worker_qualification

        path, expected = self.profile.compatibility_path, self.profile.compatibility_sha256
        if not path or not expected:
            return False
        try:
            # The CLI path is taken only from the current reviewed qualification.
            verify_worker_qualification(path, expected)
            data = read_document(Path(path))
            binaries = data.get("binaries")
            cli = binaries.get("codex_cli") if isinstance(binaries, dict) else None
            cli_path = cli.get("path") if isinstance(cli, dict) else None
            if not isinstance(cli_path, str) or Path(cli_path).name.lower() != "codex.exe":
                return False
            result = processes_started_after(self.owner, cli_path, turn_started_at)
            if result:
                verify_worker_qualification(path, expected)
                self.verify_generation()
            return result
        except Exception:
            return False
