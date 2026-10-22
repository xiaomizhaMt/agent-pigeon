"""Console-free, same-environment service entry; never used for MCP stdio."""

import os
import sys
import time

from .files import atomic_write, json_bytes
from .lifecycle_files import plain
from .paths import StoreLayout
from .windows_service import scheduler_origin


def prepare(layout: StoreLayout) -> None:
    layout.initialize()
    sys.stdin = open(os.devnull, encoding="utf-8")
    sys.stdout = plain(layout.child("logs", "service.stdout.log")).open(
        "a", encoding="utf-8", buffering=1
    )
    sys.stderr = plain(layout.child("logs", "service.stderr.log")).open(
        "a", encoding="utf-8", buffering=1
    )
    for key in tuple(os.environ):
        if key.startswith(("CLAUDE_CODE_", "CODEX_")) or key in (
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
        ):
            os.environ.pop(key, None)
    origin = scheduler_origin()
    atomic_write(
        layout, layout.child("b-service-origin.json"), json_bytes({**origin, "at": time.time()})
    )
