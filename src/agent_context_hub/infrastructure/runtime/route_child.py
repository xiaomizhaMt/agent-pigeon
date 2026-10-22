"""Only the child created by this call may be killed on timeout/cancellation."""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

from agent_context_hub.adapters.message_rounds import obj


async def run_route_child(
    payload: dict[str, object],
    *,
    environment: dict[str, str] | None = None,
) -> dict[str, object]:
    bootstrap = (
        "import runpy,sys;sys.path.insert(0,sys.argv[1]);"
        "runpy.run_module('agent_context_hub.infrastructure.runtime.route_worker',run_name='__main__')"
    )
    executable = sys.executable
    if Path(executable).name.casefold() == "pythonw.exe":
        executable = str(Path(executable).with_name("python.exe"))
    args = (
        (sys.executable, "message-route-worker")
        if getattr(sys, "frozen", False)
        else (
            executable,
            "-B",
            "-X",
            "utf8",
            "-c",
            bootstrap,
            str(Path(__file__).resolve().parents[3]),
        )
    )
    spawn = asyncio.create_task(
        asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=environment,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    )
    try:
        child = await asyncio.shield(spawn)
    except asyncio.CancelledError:
        child = await spawn
        if child.returncode is None:
            child.kill()
        await child.wait()
        raise
    except OSError:
        return {"state": "not_sent", "reason": "worker_start_failed"}
    exchange = asyncio.create_task(
        child.communicate(json.dumps(payload, ensure_ascii=False).encode())
    )
    try:
        output, _ = await asyncio.wait_for(asyncio.shield(exchange), 5)
        if child.returncode != 0 or len(output) > 4096:
            return {"state": "unknown", "reason": "worker_failed"}
        return obj(json.loads(output))
    except (TimeoutError, asyncio.CancelledError, ValueError) as error:
        if child.returncode is None:
            child.kill()
        await child.wait()
        await exchange
        if isinstance(error, asyncio.CancelledError):
            raise
        return {"state": "unknown", "reason": "worker_timeout_or_invalid_result"}
