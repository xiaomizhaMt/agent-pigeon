"""Recent claimed receiver failures. Never evidence of identity or permission."""

import asyncio
import re
import time
from collections import OrderedDict

from agent_context_hub.domain.messaging import native_uuid

from .files import atomic_write, json_bytes
from .paths import StoreLayout


def error_code(error: BaseException) -> str:
    code = getattr(error, "code", None)
    return str(code) if isinstance(code, str) and re.fullmatch(r"[a-z0-9_]{1,100}", code) \
        else "receiver_exception"


class PresenceDiagnostics:
    def __init__(self, layout: StoreLayout) -> None:
        self.layout = layout
        self.failures: OrderedDict[str, tuple[str, float]] = OrderedDict()
        self._written: dict[str, tuple[str, float]] = {}

    def reason(self, actor: str) -> str | None:
        value = self.failures.get(actor)
        if value is None or not 0 <= time.time() - value[1] <= 120:
            return None
        return "receiver_not_ready:" + value[0]

    async def record(self, actor: object, error: BaseException | None) -> None:
        if not isinstance(actor, str) or not native_uuid(actor, desktop=True):
            return
        now, code = time.time(), error_code(error) if error else "presence_ok"
        previous = self._written.get(actor)
        if error is None:
            if actor not in self.failures:
                return
            self.failures.pop(actor)
            self._written.pop(actor, None)
        else:
            self.failures[actor] = (code, now)
            self.failures.move_to_end(actor)
            while len(self.failures) > 64:
                removed, _ = self.failures.popitem(last=False)
                self._written.pop(removed, None)
            if previous and previous[0] == code and now - previous[1] < 60:
                return
            self._written[actor] = (code, now)
        payload = json_bytes({
            "format": "ach.receiver.presence/1", "identity_verified": False,
            "updated_at": now,
            "failures": [
                {"claimed_desktop_id": key, "code": value[0], "at": value[1]}
                for key, value in self.failures.items()
            ],
        })
        try:
            await asyncio.wait_for(asyncio.to_thread(
                atomic_write, self.layout, self.layout.child("logs", "receiver-presence.json"),
                payload,
            ), .25)
        except Exception:
            pass
