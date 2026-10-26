"""Bounded receiver diagnostics, with no credentials, message text, or pipe addresses."""

import os
import re
import time

from agent_context_hub.domain.messaging import native_uuid

from .files import atomic_write, json_bytes
from .paths import StoreLayout


def outcome(value: dict[str, object]) -> dict[str, object]:
    state, reason = value.get("state"), value.get("reason")
    if state not in ("not_sent", "write_unconfirmed", "unknown"):
        return {"state": "unknown", "reason": "native_result_unrecognized"}
    if reason is not None and (
        not isinstance(reason, str) or re.fullmatch(r"[a-z0-9_]{1,100}", reason) is None
    ):
        return {"state": "unknown", "reason": "worker_result_invalid"}
    return {"state": state, "reason": reason}


class ReceiverDiagnostics:
    def __init__(self, layout: StoreLayout, boot_id: str) -> None:
        if not native_uuid(boot_id):
            raise ValueError("receiver_boot_id")
        self.layout = layout
        self.path = layout.child("logs", "receiver-" + boot_id + ".json")
        self.value: dict[str, object] = {
            "format": "ach.receiver.diagnostics/1", "boot_id": boot_id,
        }
        self._early: tuple[str, str, float] | None = None

    def early(
        self, stage: str, *, error: BaseException | None = None,
        registration: dict[str, object] | None = None,
    ) -> None:
        from .presence_diagnostics import error_code
        from .windows_process import process_info

        now, code = time.time(), error_code(error) if error else "presence_ok"
        if self._early and self._early[:2] == (stage, code) and now - self._early[2] < 60:
            return
        self._early = (stage, code, now)
        # Identity values here are local observations, not an accepted Hub lease.
        early: dict[str, object] = {"pid": os.getpid(), "stage": stage, "at": now}
        try:
            early["started_at"] = process_info(os.getpid()).started_at
        except Exception:
            pass
        for key in ("desktop_id", "native_id"):
            value = (registration or {}).get(key)
            if isinstance(value, str) and native_uuid(value, desktop=key == "desktop_id"):
                early[key] = value
        self.value["early"] = early
        self.record(stage, error=error)

    def record(
        self, stage: str, *, item_id: object = None, permit_id: object = None,
        result: dict[str, object] | None = None, error: BaseException | None = None,
        elapsed_ms: float | None = None,
    ) -> None:
        now = time.time()
        self.value.update(stage=stage, updated_at=now)
        if stage in ("claim_failed", "claim_expired"):
            self.value.pop("item_id", None)
            self.value.pop("permit_id", None)
        for key, value in (("item_id", item_id), ("permit_id", permit_id)):
            if isinstance(value, str) and native_uuid(value):
                self.value[key] = value
        if result is not None:
            self.value["last_result"] = {
                **outcome(result), "at": now,
                "item_id": self.value.get("item_id"), "permit_id": self.value.get("permit_id"),
            }
        if error is not None:
            code = getattr(error, "code", None)
            self.value["last_failure"] = {
                "stage": stage, "at": now, "error_type": type(error).__name__,
                "code": code if isinstance(code, str)
                and re.fullmatch(r"[a-z0-9_]{1,100}", code) else "receiver_exception",
                "elapsed_ms": elapsed_ms,
                "item_id": self.value.get("item_id"),
                "permit_id": self.value.get("permit_id"),
            }
        try:
            atomic_write(self.layout, self.path, json_bytes(self.value))
        except (OSError, ValueError):
            # Diagnostics must never suppress a known executor result or trigger another attempt.
            pass
