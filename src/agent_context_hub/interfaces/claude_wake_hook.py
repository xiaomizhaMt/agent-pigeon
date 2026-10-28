"""Stdlib Claude Stop hook for B reply notices. It wakes the model only on a Hub permit."""

import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO

from agent_context_hub.infrastructure.runtime.client import Connection, call, connection
from agent_context_hub.infrastructure.runtime.codec import mapping, string
from agent_context_hub.infrastructure.runtime.json_fields import JsonFields
from agent_context_hub.infrastructure.runtime.paths import StoreLayout

MAX_INPUT_BYTES = 64 * 1024
# Below the installed 1500 s hook timeout, leaving room for the exit report.
RUN_SECONDS = 1440
# One Hub hold (about 25 s) plus transport margin.
WAIT_SECONDS = 30
EXIT_SECONDS = 5
MAX_TEXT = 1024
WAIT_PATH = "/v2/messaging/claude-wake/wait"
EXIT_PATH = "/v2/messaging/claude-wake/exit"


def token(value: object) -> str:
    text = string(value)
    if str(uuid.UUID(text)) != text:
        raise ValueError("wake_identifier")
    return text


def wake_line(text: object, notice_id: str, permit_id: str) -> str:
    # A fixed hint followed by a standalone marker, matching the observed native record.
    line = string(text)
    parts = line.split("\n")
    if (
        not line
        or len(line) > MAX_TEXT
        or any(c in line for c in "\r\x00")
        or len(parts) != 2
        or not parts[0].startswith("回复已就绪：")
        or parts[1] != f"ACH-WAKE notice={notice_id} permit={permit_id}"
    ):
        raise ValueError("wake_text")
    return line


def run(
    layout: StoreLayout,
    *,
    stdin: BinaryIO,
    stderr: BinaryIO,
    connect: Callable[..., Connection] = connection,
    request: Callable[..., object] = call,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    deadline = clock() + RUN_SECONDS
    try:
        raw = stdin.read(MAX_INPUT_BYTES + 1)
        if len(raw) > MAX_INPUT_BYTES:
            return 0
        fields = JsonFields(raw.decode("utf-8")).root
        if fields.get("hook_event_name") != "Stop":
            return 0
        if type(fields.get("stop_hook_active")) is not bool:
            return 0
        session_id = str(uuid.UUID(string(fields.get("session_id"))))
        waiter = {
            "session_id": session_id,
            "waiter_id": str(uuid.uuid4()),
            "stop_hook_active": fields.get("stop_hook_active") is True,
        }
        # No environment variable or native messaging credential; only the Hub is contacted.
        target = connect(layout, hook=True)
        while (left := deadline - clock()) > 1:
            seconds = min(WAIT_SECONDS, left)
            reply = mapping(
                request(
                    target,
                    WAIT_PATH,
                    post=True,
                    payload=waiter,
                    timeout=seconds,
                    total_timeout=seconds,
                    hook=True,
                )
            )
            state = reply.get("state")
            if state == "wait":
                continue
            if state != "permit":
                return 0
            notice_id = token(reply.get("notice_id"))
            permit_id = token(reply.get("permit_id"))
            line = wake_line(reply.get("text"), notice_id, permit_id)
            seconds = min(EXIT_SECONDS, max(deadline - clock(), 0.1))
            report = mapping(
                request(
                    target,
                    EXIT_PATH,
                    post=True,
                    payload={**waiter, "notice_id": notice_id, "permit_id": permit_id},
                    timeout=seconds,
                    total_timeout=seconds,
                    hook=True,
                )
            )
            # The Hub records the exit first, so a wake it cannot account for never happens.
            if report.get("state") != "exit_recorded":
                return 0
            stderr.write((line + "\n").encode("utf-8"))
            stderr.flush()
            return 2
    except Exception:
        return 0
    return 0


def main(argv: list[str]) -> int:
    # Parsed by hand: argparse may print usage to stderr, and stderr is the wake channel.
    try:
        store: Path | None = None
        commands: list[str] = []
        rest = list(argv)
        while rest:
            item = rest.pop(0)
            if item in ("--store", "--config"):
                value = rest.pop(0)
                if item == "--store":
                    store = Path(value)
            elif item.startswith(("--store=", "--config=")):
                key, value = item.split("=", 1)
                if key == "--store":
                    store = Path(value)
            else:
                commands.append(item)
        if store is None or commands != ["claude-wake-hook"]:
            return 0
        package_file = Path(__file__).resolve()
        app_root = (
            package_file.parents[3] if package_file.parents[2].name == "src" else Path(sys.prefix)
        )
        layout = StoreLayout.resolve(store, application_root=app_root)
    except Exception:
        return 0
    return run(layout, stdin=sys.stdin.buffer, stderr=sys.stderr.buffer)
