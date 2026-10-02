import json
import os
import time
import uuid
from collections.abc import Callable
from pathlib import Path

from .paths import StoreLayout


async def finish_io[T](operation: Callable[[], T]) -> T:
    """Do not release ownership while a cancelled caller's file write still runs."""
    import asyncio

    task = asyncio.create_task(asyncio.to_thread(operation))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


def atomic_write(layout: StoreLayout, destination: Path, data: bytes) -> None:
    if not destination.resolve().is_relative_to(layout.root):
        raise ValueError("destination_outside_store")
    # Temporary files stay in the same store/volume and never contain source-derived names.
    temporary = layout.child("tmp", uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("xb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        # Windows readers/scanners can briefly deny delete sharing. Keep the old file and
        # the same complete temporary payload until replacement succeeds, or fail boundedly.
        delays = (0.01, 0.02, 0.04, 0.08, 0.15)
        for attempt in range(len(delays) + 1):
            try:
                os.replace(temporary, destination)
                break
            except PermissionError as exc:
                if (
                    os.name != "nt"
                    or getattr(exc, "winerror", None) not in (5, 32, 33)
                    or attempt == len(delays)
                ):
                    raise
                time.sleep(delays[attempt])
    finally:
        temporary.unlink(missing_ok=True)


def json_bytes(value: object) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n"
    ).encode("utf-8", errors="strict")
