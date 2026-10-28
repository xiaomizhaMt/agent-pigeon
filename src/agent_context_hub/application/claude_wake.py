"""Ephemeral waiter ownership. Notice permits and exit reports remain in the ledger."""

import time
from collections.abc import Callable
from dataclasses import dataclass

from agent_context_hub.domain.message_routes import RouteSession, WakeCaller

HOLD_SECONDS = 25.0
WAITER_SECONDS = 1440.0
LEASE_SECONDS = 35.0
GRACE_SECONDS = 5.0
EXIT_SECONDS = 3.0
CONFIRM_SECONDS = 60.0


@dataclass
class Waiter:
    caller: WakeCaller
    waiter_id: str
    started: float
    seen: float
    consumed: bool = False


class WakeWaiters:
    """Called under the orchestration lock; an older process cannot reclaim latest status."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.values: dict[tuple[str, str], Waiter] = {}
        self.grace: dict[str, float] = {}

    @staticmethod
    def key(session: RouteSession) -> tuple[str, str]:
        return session.session_id, session.generation

    def register(self, caller: WakeCaller, waiter_id: str) -> Waiter | None:
        now, key = self.clock(), self.key(caller.session)
        old = self.values.get(key)
        if old is not None:
            if old.caller.owner == caller.owner:
                if (
                    old.waiter_id != waiter_id
                    or old.consumed
                    or now - old.started >= WAITER_SECONDS
                ):
                    return None
                old.seen, old.caller = now, caller
                return old
            if (caller.process_started_at, caller.process_id) <= (
                old.caller.process_started_at,
                old.caller.process_id,
            ):
                return None
        self.values[key] = Waiter(caller, waiter_id, now, now)
        return self.values[key]

    def latest(self, waiter: Waiter) -> bool:
        return self.values.get(self.key(waiter.caller.session)) is waiter

    def active(self, session: RouteSession) -> bool:
        waiter = self.values.get(self.key(session))
        now = self.clock()
        return bool(
            waiter is not None
            and not waiter.consumed
            and now - waiter.seen < LEASE_SECONDS
            and now - waiter.started < WAITER_SECONDS
        )

    def retire(self, waiter: Waiter) -> None:
        if self.latest(waiter):
            waiter.consumed = True

    def fallback_maybe(self, session: RouteSession, notice_id: str) -> bool:
        if self.active(session):
            return False
        begin = self.grace.get(notice_id)
        return begin is None or self.clock() - begin >= GRACE_SECONDS

    def fallback_ready(self, session: RouteSession, notice_id: str) -> bool:
        if self.active(session):
            return False
        begin = self.grace.setdefault(notice_id, self.clock())
        return self.clock() - begin >= GRACE_SECONDS

    def prune(self, pending_ids: set[str]) -> None:
        self.grace = {key: value for key, value in self.grace.items() if key in pending_ids}
        now = self.clock()
        self.values = {
            key: value
            for key, value in self.values.items()
            if now - value.started < WAITER_SECONDS + CONFIRM_SECONDS
        }
