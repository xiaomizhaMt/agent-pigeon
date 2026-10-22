"""Read installed process images and package code. No native messages or credentials."""

import ctypes
import hashlib
import json
import os
import struct
import subprocess
from ctypes import wintypes as w
from pathlib import Path

from agent_context_hub.domain.message_routes import RouteError

from .codex_host import image_path
from .windows_process import file_version


def file_identity(path: Path) -> list[int]:
    if not path.is_absolute() or any(
        p.is_symlink() or p.is_junction() for p in (path, *path.parents)
    ):
        raise RouteError("configuration_path_unverified")
    s = path.stat()
    return [s.st_ino, s.st_size, s.st_mtime_ns]


def file_digest(path: Path) -> str:
    before = file_identity(path)
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if file_identity(path) != before:
        raise RouteError("binary_changed_during_read")
    return digest


def running_native_processes() -> dict[str, tuple[tuple[int, str], ...]]:
    if os.name != "nt":
        raise RouteError("unsupported_platform")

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
    api.CreateToolhelp32Snapshot.argtypes = [w.DWORD, w.DWORD]
    api.CreateToolhelp32Snapshot.restype = w.HANDLE
    for name in ("Process32FirstW", "Process32NextW"):
        getattr(api, name).argtypes = [w.HANDLE, ctypes.POINTER(Entry)]
        getattr(api, name).restype = w.BOOL
    api.CloseHandle.argtypes = [w.HANDLE]
    handle = api.CreateToolhelp32Snapshot(2, 0)
    if handle == w.HANDLE(-1).value:
        raise RouteError("process_inventory_unavailable")
    images: dict[int, str] = {}
    parents: dict[int, int] = {}
    try:
        entry = Entry()
        entry.size = ctypes.sizeof(Entry)
        more = api.Process32FirstW(handle, ctypes.byref(entry))
        while more:
            parents[entry.pid] = entry.parent
            if entry.exe.casefold() in ("claude.exe", "codex.exe", "chatgpt.exe"):
                try:
                    images[entry.pid] = image_path(entry.pid)
                except Exception:
                    pass  # Exited or inaccessible processes do not establish a binary version.
            more = api.Process32NextW(handle, ctypes.byref(entry))
    finally:
        api.CloseHandle(handle)
    found: dict[str, set[tuple[int, str]]] = {}
    desktop_pids = {
        pid
        for pid, path in images.items()
        if "windowsapps" in (part.casefold() for part in Path(path).parts)
        and Path(path).name.casefold() in ("chatgpt.exe", "claude.exe")
    }
    for pid, path in images.items():
        name = Path(path).name.casefold()
        if pid in desktop_pids:
            role = "codex_desktop" if name == "chatgpt.exe" else "claude_desktop"
        else:
            parent, belongs = pid, False
            for _ in range(8):
                parent = parents.get(parent, 0)
                if parent in desktop_pids:
                    belongs = True
                    break
                if not parent:
                    break
            if not belongs or name not in ("claude.exe", "codex.exe"):
                continue
            role = "codex_cli" if name == "codex.exe" else "claude_cli"
        found.setdefault(role, set()).add((pid, os.path.normcase(path)))
    return {key: tuple(sorted(value)) for key, value in found.items()}


def running_images() -> dict[str, tuple[str, ...]]:
    return {
        role: tuple(sorted({path for _, path in rows}))
        for role, rows in running_native_processes().items()
    }


def inspect_binaries() -> dict[str, dict[str, object]]:
    processes = running_native_processes()
    paths = {role: tuple(sorted({path for _, path in rows})) for role, rows in processes.items()}
    result: dict[str, dict[str, object]] = {}
    for role in ("codex_desktop", "codex_cli", "claude_desktop", "claude_cli"):
        values = paths.get(role, ())
        if len(values) != 1:
            raise RouteError("binary_not_uniquely_observed:" + role)
        path = Path(values[0])
        item: dict[str, object] = {
            "path": str(path),
            "version": file_version(str(path)),
            "sha256": file_digest(path),
        }
        if role == "codex_cli":
            item["display_version"] = (
                subprocess.check_output(
                    [str(path), "--version"],
                    timeout=5,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                .decode("utf-8")
                .strip()
            )
        if role == "claude_cli":
            from .claude_peer import registration_identity

            versions = {registration_identity(Path.home(), pid)[2] for pid, _ in processes[role]}
            if len(versions) != 1:
                raise RouteError("claude_registration_version_ambiguous")
            item["registry_version"] = versions.pop()
        result[role] = item
    return result


def installed_desktops() -> dict[str, dict[str, str]]:
    from .windows_service import powershell_json

    return powershell_json(
        "$answer = @{}; "
        "foreach ($name in @('OpenAI.Codex','Claude')) { "
        "$p = @(Get-AppxPackage -Name $name | Where-Object { -not $_.IsResourcePackage }); "
        "if ($p.Count -ne 1) { throw 'installed_package_not_unique' }; "
        "$answer[$name] = @{path=[string]$p[0].InstallLocation;version=[string]$p[0].Version} "
        "}; $answer | ConvertTo-Json -Compress",
        {},
    )


def codex_modules(desktop: str) -> list[list[str]]:
    archive = Path(desktop).parent / "resources/app.asar"
    needles = (b"thread-owner-discovery", b"codex-ipc", b"case`threads`:")
    found: list[list[str]] = []
    with archive.open("rb") as stream:
        _, header_size, _, length = struct.unpack("<4I", stream.read(16))
        if length > 32 * 1024 * 1024:
            raise RouteError("native_module_unverified")
        header = json.loads(stream.read(length))
        for name, item in header["files"][".vite"]["files"]["build"]["files"].items():
            if not name.endswith(".js") or "offset" not in item or item["size"] > 16 * 1024 * 1024:
                continue
            stream.seek(8 + header_size + int(item["offset"]))
            raw = stream.read(item["size"])
            if any(n in raw for n in needles) or name.startswith("main-"):
                found.append([".vite/build/" + name, hashlib.sha256(raw).hexdigest()])
    if len(found) < 2:
        raise RouteError("native_module_unverified")
    return sorted(found)


def code_files(code_root: Path) -> dict[str, str]:
    package = code_root / "src/agent_context_hub"
    if not package.is_dir():
        package = code_root
    if not (package / "__init__.py").is_file():
        raise RouteError("code_root_unverified")
    paths = sorted(
        p
        for p in package.rglob("*")
        if p.is_file() and p.suffix in (".py", ".sql", ".js", ".html", ".css")
    )
    launcher = code_root / "scripts/run_hub.py"
    if launcher.is_file():
        paths.append(launcher)
    return {str(p.resolve()): file_digest(p.resolve()) for p in paths}
