"""Bounded owner of exactly one child; never kills a client or the resident MCP."""

import asyncio
import json
import os
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

from pydantic import TypeAdapter

from agent_context_hub.domain.message_tasks import WORKER_SECONDS, WorkerResult, WriteTicket

RESULT = TypeAdapter(WorkerResult)


async def run_child(
    command: tuple[str, ...], raw: bytes, *, timeout: float = WORKER_SECONDS
) -> WorkerResult:
    spawn = asyncio.create_task(
        asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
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
        return WorkerResult("not_sent", "worker_start_failed")
    exchange = asyncio.create_task(child.communicate(raw))
    try:
        output, _ = await asyncio.wait_for(asyncio.shield(exchange), timeout)
        if child.returncode != 0 or len(output) > 4096:
            return WorkerResult("unknown_after_claim", "worker_failed")
        try:
            return RESULT.validate_json(output, strict=True, extra="forbid")
        except Exception:
            return WorkerResult("unknown_after_claim", "worker_failed")
    except (TimeoutError, asyncio.CancelledError) as error:
        if child.returncode is None:
            try:
                child.kill()  # The Popen handle, never a PID found by name or a process tree.
            except ProcessLookupError:
                pass
        await child.wait()
        await exchange
        if isinstance(error, asyncio.CancelledError):
            raise
        return WorkerResult("unknown_after_claim", "worker_timeout")


class NativeMessageWorker:
    async def run(self, ticket: WriteTicket) -> WorkerResult:
        raw = json.dumps(asdict(ticket), ensure_ascii=False, allow_nan=False).encode("utf-8")
        # Source-launcher sys.path changes aren't inherited by a fresh Python process.
        bootstrap = (
            "import runpy,sys;sys.path.insert(0,sys.argv[1]);"
            "runpy.run_module('agent_context_hub.infrastructure.runtime.claude_message_worker',run_name='__main__')"
        )
        return await run_child(
            (
                sys.executable,
                "-B",
                "-X",
                "utf8",
                "-c",
                bootstrap,
                str(Path(__file__).resolve().parents[3]),
            ),
            raw,
        )
