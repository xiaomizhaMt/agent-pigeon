import asyncio
from dataclasses import dataclass, replace
from typing import Protocol

from agent_context_hub.domain.errors import HubError
from agent_context_hub.domain.inventory_types import (
    ExcludedCandidate,
    HookScope,
    InventoryCoverage,
    InventoryDecision,
    InventoryMember,
    InventoryRead,
    TitleState,
)
from agent_context_hub.domain.models import NativeIdentity
from agent_context_hub.domain.projects import ClientProject
from agent_context_hub.domain.relevance import classify_inventory

from .native_ports import CurrentClients
from .service import HubService


class InventoryPort(Protocol):
    async def inventory(self, timeout: float = 1.0) -> InventoryRead: ...


class ExplicitInventory:
    """An explicit actor list is exhaustive only for that configured list."""

    def __init__(self, clients: CurrentClients, scopes: tuple[HookScope, ...]) -> None:
        self.clients, self.scopes = clients, scopes

    async def inventory(self, timeout: float = 1.0) -> InventoryRead:
        members, coverage = [], []
        deadline = asyncio.get_running_loop().time() + timeout
        for endpoint in ("codex", "claude"):
            enabled = tuple(s for s in self.scopes if s.endpoint == endpoint)
            if not enabled:
                continue
            if any(not s.identities for s in enabled):
                coverage.append(
                    InventoryCoverage(endpoint, issues=(endpoint + "_inventory_unavailable",))
                )
                continue
            actors = tuple(sorted({i for s in enabled for i in s.identities}))
            complete = True
            for actor in actors:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    complete = False
                    break
                try:
                    current = await self.clients.identify(endpoint, actor)
                    trusted = current.identity.endpoint == endpoint and (
                        current.project.desktop_id == actor
                        if endpoint == "claude"
                        else current.identity.session_id == actor
                    )
                    members.append(
                        InventoryMember(
                            current.identity,
                            current.title,
                            current.title_state,
                            current.project,
                            endpoint,
                            actor,
                            None if trusted else "identity_metadata_conflict",
                            trusted,
                        )
                    )
                except OSError, ValueError, HubError:
                    members.append(
                        InventoryMember(
                            NativeIdentity(endpoint, actor) if endpoint == "codex" else None,
                            None,
                            TitleState.UNKNOWN,
                            ClientProject(),
                            endpoint,
                            actor,
                            "inventory_record_unavailable",
                            False,
                        )
                    )
            coverage.append(
                InventoryCoverage(
                    endpoint, actors, complete, () if complete else ("inventory_timeout",)
                )
            )
        identities = [m.identity for m in members if m.identity is not None]
        unique = len(set(identities)) == len(identities)
        complete = (
            unique
            and all(c.complete and not c.issues for c in coverage)
            and all(
                m.identity is not None
                and not m.identity_issue
                and m.fields_trusted
                and m.title_state != TitleState.UNKNOWN
                and m.project.kind != "unknown"
                for m in members
            )
        )
        return InventoryRead(
            tuple(members),
            complete,
            ()
            if complete
            else ("inventory_incomplete",)
            if unique
            else ("duplicate_inventory_identity",),
            tuple(coverage),
            2,
        )


@dataclass(frozen=True)
class InventoryObservation:
    version: str
    observed_at: float
    value: InventoryRead


@dataclass(frozen=True)
class InventoryDiagnosis:
    diagnosis_id: str
    scope_id: str
    current: InventoryMember
    observation: InventoryObservation
    decision: InventoryDecision
    pair_id: str | None = None
    candidate_total: int = 0
    problem_total: int = 0


class InventoryService:
    def __init__(self, hub: HubService, reader: InventoryPort) -> None:
        self.hub, self.reader = hub, reader
        self.scan_budget = 1.0
        self._task: asyncio.Task[InventoryRead] | None = None
        self._started = 0.0
        self._observed_at = 0.0
        self._version = ""
        self._serial = 0
        self._published_serial = 0
        self._publish_lock = asyncio.Lock()
        self.latest: InventoryObservation | None = None
        self.diagnoses: dict[str, InventoryDiagnosis] = {}

    async def capture(self) -> InventoryObservation:
        loop = asyncio.get_running_loop()
        if self._task is None or self._task.done():
            if self._task is not None and not self._task.cancelled():
                self._task.exception()
            self._serial += 1
            self._version = self.hub.ids.new()
            self._started = loop.time()
            self._observed_at = self.hub.clock.now()
            self._task = asyncio.create_task(self.reader.inventory(self.scan_budget))
        task, serial, version, at = self._task, self._serial, self._version, self._observed_at
        remaining = max(0.0, self.scan_budget - (loop.time() - self._started))
        done, _ = await asyncio.wait((task,), timeout=remaining)
        if done:
            value = task.result()
        else:
            # Never await cancellation of a possibly blocked filesystem read. The
            # single in-flight read is shared, and its late value is not published.
            value = InventoryRead(
                (),
                False,
                ("inventory_timeout",),
                tuple(
                    InventoryCoverage(e, issues=("inventory_timeout",)) for e in ("codex", "claude")
                ),
                2,
            )
        observation = InventoryObservation(version, at, value)
        async with self._publish_lock:
            if serial > self._published_serial:
                self._published_serial = serial
                self.latest = observation
                await self.hub.set_inventory(value, observed_at=at)
        return observation

    async def refresh(self) -> InventoryRead:
        return (await self.capture()).value

    def assess(
        self,
        observation: InventoryObservation,
        current: InventoryMember,
        scopes: tuple[HookScope, ...],
        excluded: tuple[ExcludedCandidate, ...],
        *,
        scope_id: str,
        pair_id: str | None = None,
    ) -> InventoryDiagnosis:
        decision = classify_inventory(current, observation.value, scopes, excluded)
        if self.latest is not None and self.latest.version != observation.version:
            decision = InventoryDecision("unavailable", "index_unavailable")
        # Diagnostics retain bounded relevant summaries, not 64 full inventories.
        small_observation = replace(
            observation, value=InventoryRead((), observation.value.complete)
        )
        diagnosis = InventoryDiagnosis(
            self.hub.ids.new(),
            scope_id,
            current,
            small_observation,
            replace(
                decision, candidates=decision.candidates[:100], problems=decision.problems[:100]
            ),
            pair_id,
            len(decision.candidates),
            len(decision.problems),
        )
        key = scope_id + ":" + current.endpoint
        self.diagnoses.pop(key, None)
        self.diagnoses[key] = diagnosis
        while len(self.diagnoses) > 64:
            self.diagnoses.pop(next(iter(self.diagnoses)))
        return diagnosis

    async def close(self) -> None:
        if self._task is not None:
            try:
                await self._task
            except OSError, ValueError, HubError, asyncio.CancelledError:
                pass
