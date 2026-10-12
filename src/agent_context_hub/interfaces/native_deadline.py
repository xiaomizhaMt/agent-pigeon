"""One output and a process exit even if native-hook I/O or a worker cannot finish."""

import io
import os
import sys
import threading
import time
from collections.abc import Callable
from contextlib import redirect_stdout

from agent_context_hub.domain.native_limits import HOOK_SECONDS
from agent_context_hub.infrastructure.runtime.files import json_bytes

TIMEOUT_BLOCK = json_bytes(
    {
        "decision": "block",
        "reason": "上下文核验超时（native_hook_timeout）。草稿保存结果未确认，"
        "请保留客户端输入，不要自动重发。",
    }
)
UNKNOWN_BLOCK = json_bytes(
    {
        "decision": "block",
        "reason": "无法完成上下文核验（native_context_unknown）。草稿保存结果未确认，"
        "请保留客户端输入，不要自动重发。",
    }
)


def bounded_native_hook(operation: Callable[[], int], timeout: float = HOOK_SECONDS) -> int:
    output = sys.stdout.buffer
    finished = threading.Event()
    lock = threading.Lock()
    deadline = time.monotonic() + timeout

    def emit(data: bytes) -> None:
        with lock:
            if finished.is_set():
                return
            finished.set()
            output.write(data)
            output.flush()

    def expire() -> None:
        if finished.wait(max(0.0, deadline - time.monotonic())):
            return
        try:
            emit(TIMEOUT_BLOCK)
        finally:
            # A daemon stuck in input, metadata, draft I/O or browser launch must
            # not turn a deliberate block into the outer client's timeout failure.
            os._exit(0)

    threading.Thread(target=expire, daemon=True, name="native-hook-deadline").start()
    buffer = io.BytesIO()
    captured = io.TextIOWrapper(buffer, encoding="utf-8", write_through=True)
    try:
        with redirect_stdout(captured):
            result = operation()
        captured.flush()
        data = buffer.getvalue()
        if time.monotonic() >= deadline:
            data = TIMEOUT_BLOCK
        elif result != 0 or len(data) > 16_384:
            data = UNKNOWN_BLOCK
    except BaseException:
        data = UNKNOWN_BLOCK
    emit(data)
    return 0
