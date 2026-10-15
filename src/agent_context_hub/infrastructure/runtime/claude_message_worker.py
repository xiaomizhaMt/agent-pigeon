"""Single receiver-owned child; no service/client startup, retries or further children.

Only this module's guarded main performs native I/O. B1.3 composition never enables it.
"""

import ctypes
import hashlib
import json
import os
import sys
import threading
import time
from collections.abc import Callable
from ctypes import wintypes as w
from pathlib import Path
from typing import Protocol

from pydantic import TypeAdapter

from agent_context_hub.adapters.message_envelope import CLOSING, OPENING
from agent_context_hub.adapters.projects import windows_directory
from agent_context_hub.domain.message_tasks import WORKER_SECONDS, WorkerResult, WriteTicket
from agent_context_hub.domain.messaging import MAX_FRAME_BYTES, native_uuid

from .claude_peer import checked_path, claude_chain
from .message_evidence import anchor_unchanged
from .windows_process import ancestry, process_info

TICKET = TypeAdapter(WriteTicket)


def start_watchdog(seconds: float = WORKER_SECONDS) -> threading.Timer:
    # The parent may be suspended/killed while a native synchronous call is blocked.
    # Terminate only this worker even if its parent's process watchdog disappears.
    timer = threading.Timer(seconds, lambda: os._exit(124))
    timer.daemon = True
    timer.start()
    return timer


class Pipe(Protocol):
    def write(self, raw: bytes) -> None: ...
    def auth_open(self) -> bool: ...
    def close(self) -> None: ...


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


def transmit(
    pipe: Pipe, token: str, frame: bytes, before_message: Callable[[], bool]
) -> WorkerResult:
    attempted = False
    try:
        pipe.write((json.dumps({"type": "auth", "token": token}) + "\n").encode("utf-8"))
        if not pipe.auth_open():
            return WorkerResult("not_sent", "auth_failed")
        if not before_message():
            return WorkerResult("not_sent", "preflight_rejected")
        attempted = True  # Any failure/partial write from this point is ambiguous.
        pipe.write(frame)
        return WorkerResult("write_unconfirmed", "frame_written")
    except OSError:
        return (
            WorkerResult("unknown_after_claim", "frame_write_failed")
            if attempted
            else WorkerResult("not_sent", "auth_failed")
        )
    finally:
        pipe.close()


def preflight(ticket: WriteTicket, address: str) -> bool:
    if not 0 < ticket.expires_at - time.time() <= 3:
        return False
    expected = ticket.receiver.runtime
    chain = ancestry(os.getpid())
    if len(chain) != 4:
        return False
    parent, cli, desktop = claude_chain(chain[1:])
    if (
        parent.pid,
        parent.started_at,
        cli.pid,
        cli.started_at,
        desktop.pid,
        desktop.started_at,
    ) != (
        expected.generation.pid,
        expected.generation.started_at,
        expected.cli_pid,
        expected.cli_started_at,
        expected.desktop_pid,
        expected.desktop_started_at,
    ):
        return False
    if (cli.version, desktop.version) != expected.versions[1:]:
        return False
    path = checked_path(Path.home() / ".claude/sessions" / f"{cli.pid}.json")
    with path.open("rb") as stream:
        raw = stream.read(65537)
    if len(raw) > 65536:
        return False
    row = json.loads(raw)
    if not isinstance(row, dict):
        return False
    stamp = row.get("statusUpdatedAt")
    if type(stamp) not in (int, float) or not isinstance(stamp, (int, float)):
        return False
    return (
        (
            row.get("pid"),
            row.get("sessionId"),
            row.get("hostSessionId"),
            row.get("entrypoint"),
            row.get("version"),
        )
        == (
            cli.pid,
            ticket.receiver.peer.native_id,
            ticket.receiver.peer.actor_id,
            "claude-desktop",
            expected.versions[0],
        )
        and row.get("messagingSocketPath") == address
        and row.get("status") == "idle"
        and type(stamp) in (int, float)
        and ticket.source.latest_activity_at is not None
        and ticket.source.latest_activity_at <= stamp / 1000 <= time.time()
        and windows_directory(row.get("cwd")) == ticket.receiver.peer.project.directory
        and anchor_unchanged(ticket.source, exact_end=True)
        and process_info(parent.pid) == parent
        and process_info(cli.pid) == cli
        and time.time() < ticket.expires_at
    )


def main() -> int:
    watchdog = start_watchdog()
    # Native values arrive only through the receiver's inherited environment, never stdin/argv.
    token = os.environ.pop("CLAUDE_CODE_MESSAGING_TOKEN", "")
    address = os.environ.pop("CLAUDE_CODE_MESSAGING_SOCKET", "")
    result = WorkerResult("not_sent", "preflight_rejected")
    try:
        raw = sys.stdin.buffer.read(32769)
        if len(raw) > 32768 or not token or not address:
            raise ValueError("worker_input")
        ticket = TICKET.validate_json(raw, strict=True, extra="forbid")
        if (
            os.environ.get("CLAUDE_CODE_SESSION_ID"),
            os.environ.get("CLAUDE_CODE_HOST_SESSION_ID"),
        ) != (ticket.receiver.peer.native_id, ticket.receiver.peer.actor_id):
            raise ValueError("identity")
        frame = ticket.frozen.frame.encode("utf-8")
        parsed = json.loads(frame)
        if (
            not 0 < len(frame) <= MAX_FRAME_BYTES
            or not isinstance(parsed, dict)
            or parsed.get("msgV") != 1
            or parsed.get("type") != "user"
            or parsed.get("priority") != "next"
            or not native_uuid(parsed.get("msg_id", ""))
            or parsed.get("uuid") != parsed.get("msg_id")
            or parsed.get("message")
            != {"role": "user", "content": OPENING + ticket.frozen.body + CLOSING}
            or hashlib.sha256(ticket.frozen.body.encode("utf-8")).hexdigest()
            != ticket.frozen.body_sha256
            or not preflight(ticket, address)
        ):
            raise ValueError("preflight")
        try:
            pipe = WindowsMessagePipe(address)
        except OSError:
            result = WorkerResult("not_sent", "pipe_open_failed")
        else:
            # Opening the pipe is not sending. Recheck after an unexpectedly slow open.
            if not preflight(ticket, address):
                pipe.close()
            else:
                result = WorkerResult("unknown_after_claim", "worker_failed")
                result = transmit(pipe, token, frame, lambda: preflight(ticket, address))
    except Exception:
        # Never stringify exceptions which could include native data.
        pass
    sys.stdout.write(json.dumps({"state": result.state, "reason": result.reason}) + "\n")
    sys.stdout.flush()
    watchdog.cancel()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
