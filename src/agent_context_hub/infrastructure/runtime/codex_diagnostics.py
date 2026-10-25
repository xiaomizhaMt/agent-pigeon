"""Best-effort bounded Codex rejection diagnostics; never affects a send outcome."""

import json
import time

from agent_context_hub.adapters.native_rejections import safe_rejection
from agent_context_hub.domain.messaging import native_uuid

from .files import atomic_write, json_bytes
from .paths import StoreLayout


class CodexRejectionDiagnostics:
    def __init__(self, layout: StoreLayout) -> None:
        self.layout = layout
        self.path = layout.child("logs", "codex-native-rejections.json")
        self.events: list[dict[str, object]] = []
        try:
            if any(p.is_symlink() or p.is_junction() for p in (self.path, *self.path.parents)):
                raise ValueError("diagnostic_path_unverified")
            with self.path.open("rb") as stream:
                raw = stream.read(32769)
            if len(raw) <= 32768:
                doc = json.loads(raw)
                previous = doc.get("events", []) if isinstance(doc, dict) else []
                if isinstance(previous, list):
                    for value in previous[-32:]:
                        checked = self._event(value)
                        if checked is not None:
                            self.events.append(checked)
        except OSError, ValueError, TypeError:
            pass

    @staticmethod
    def _event(value: object) -> dict[str, object] | None:
        if not isinstance(value, dict):
            return None
        diagnostic = safe_rejection(value)
        item, receiver, stamp = value.get("item_id"), value.get("receiver_id"), value.get("at")
        if (
            diagnostic is None
            or not isinstance(item, str) or not native_uuid(item)
            or not isinstance(receiver, str) or not native_uuid(receiver)
            or isinstance(stamp, bool) or not isinstance(stamp, (int, float))
            or not 0 < stamp < 1e12
            or value.get("state") not in ("unknown", "not_sent")
            or value.get("reason") not in ("native_rejected", "native_owner_unavailable")
        ):
            return None
        return {
            **diagnostic, "item_id": item, "receiver_id": receiver, "at": stamp,
            "state": value["state"], "reason": value["reason"],
        }

    def record(self, item_id: str, receiver_id: str, result: dict[str, object]) -> None:
        diagnostic = safe_rejection(result.get("native_rejection"))
        if diagnostic is None:
            return
        event = self._event({
            **diagnostic, "item_id": item_id, "receiver_id": receiver_id, "at": time.time(),
            "state": result.get("state"), "reason": result.get("reason"),
        })
        if event is None:
            return
        # A result belongs to one attempted permit; repeated transport reporting is not a send.
        keys = (
            "item_id", "method", "category", "fingerprint_kind", "fingerprint", "state", "reason",
        )
        signature = tuple(event.get(k) for k in keys)
        if any(
            tuple(e.get(k) for k in keys) == signature
            for e in self.events
        ):
            return
        self.events = [*self.events[-31:], event]
        try:
            atomic_write(self.layout, self.path, json_bytes({
                "format": "ach.codex.rejections/1", "events": self.events,
            }))
        except OSError, ValueError:
            pass
