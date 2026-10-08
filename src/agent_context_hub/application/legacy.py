"""Resolution and explicit retirement of old bindings, without upgrading them."""

import asyncio
from collections.abc import Callable
from dataclasses import asdict, dataclass

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.inventory_types import InventoryRead
from agent_context_hub.domain.legacy import (
    GuardAssociation,
    binding_desktop,
    blocking_pairs,
    legacy,
)
from agent_context_hub.domain.models import NativeIdentity, ProjectKey
from agent_context_hub.domain.native_hooks import HookEvent
from agent_context_hub.domain.sync import Pair

from .inventory import InventoryObservation, InventoryService
from .legacy_ports import LegacyCatalog
from .native_ports import CurrentClients
from .service import HubService
from .sync_ports import SyncCatalog


@dataclass(frozen=True)
class LegacyCheck:
    check_id: str
    scope_id: str
    pair_ids: tuple[str, ...]
    observed_at: float


class LegacyService:
    def __init__(
        self,
        hub: HubService,
        pairs: SyncCatalog,
        catalog: LegacyCatalog,
        inventory: InventoryService,
        clients: CurrentClients | None,
        configuration: str,
        fingerprint: Callable[[object], str | None],
        operation_lock: asyncio.Lock,
    ) -> None:
        self.hub, self.pairs, self.catalog = hub, pairs, catalog
        self.inventory, self.clients = inventory, clients
        self.configuration, self.fingerprint = configuration, fingerprint
        self.operation_lock = operation_lock
        self._resolving = asyncio.Lock()
        self._last_attempt = -1.0
        self.last_observation: InventoryObservation | None = None
        self.checks: dict[str, LegacyCheck] = {}
        self.resolution_issues: dict[str, str] = {}

    def _candidate(self, pair: Pair, value: InventoryRead) -> str | None:
        if value.format_version != 2 or not any(
            c.endpoint == "claude" and not c.identities and c.complete and not c.issues
            for c in value.coverage
        ):
            return None
        member = pair.left if pair.left.identity.endpoint == "claude" else pair.right
        peers = tuple(m for m in value.members if m.endpoint == "claude")
        if any(m.identity is None or m.identity_issue or not m.fields_trusted for m in peers):
            return None
        matching = tuple(m for m in peers if m.identity == member.identity)
        if len(matching) != 1:
            return None
        found = matching[0]
        actor = found.project.desktop_id
        if (
            found.project.kind == "unknown"
            or actor is None
            or found.actor != actor
            or sum(m.actor == actor for m in peers) != 1
        ):
            return None
        return actor

    async def resolve(self, *, force: bool = False) -> None:
        async with self._resolving:
            now = self.hub.clock.now()
            if not force and 0 <= now - self._last_attempt < 30:
                return
            pairs = tuple(p for p in await self.pairs.pairs() if legacy(p))
            if not pairs:
                return
            self._last_attempt = now
            observation = await self.inventory.capture()
            self.last_observation = observation
            guards = {g.pair_id: g for g in await self.catalog.associations()}
            self.resolution_issues.clear()
            for pair in pairs:
                actor = self._candidate(pair, observation.value)
                prior = guards.get(pair.pair_id)
                member = pair.left if pair.left.identity.endpoint == "claude" else pair.right
                peers = tuple(m for m in observation.value.members if m.endpoint == "claude")
                conflicts = prior is not None and (
                    sum(m.identity == member.identity for m in peers) > 1
                    or sum(m.actor == prior.desktop_id for m in peers) > 1
                    or any(
                        m.actor == prior.desktop_id
                        and m.identity_issue
                        in ("identity_metadata_conflict", "inventory_record_changed")
                        for m in peers
                    )
                )
                if prior is not None and conflicts:

                    async def invalidate_conflict(
                        p: Pair = pair, g: GuardAssociation = prior
                    ) -> None:
                        await self.catalog.invalidate(p.pair_id, g.revision)

                    await self.hub.change(ProjectKey("legacy-guards"), invalidate_conflict)
                    self.resolution_issues[pair.pair_id] = "legacy_association_conflict"
                    continue
                if actor is None:
                    self.resolution_issues[pair.pair_id] = "identity_enumeration_unverified"
                    continue
                if prior and prior.desktop_id != actor:

                    async def invalidate(p: Pair = pair, g: GuardAssociation = prior) -> None:
                        await self.catalog.invalidate(p.pair_id, g.revision)

                    await self.hub.change(ProjectKey("legacy-guards"), invalidate)
                    self.resolution_issues[pair.pair_id] = "legacy_association_conflict"
                    continue
                member = pair.left if pair.left.identity.endpoint == "claude" else pair.right
                evidence = self.fingerprint(
                    {
                        "inventory_version": observation.version,
                        "pair_id": pair.pair_id,
                        "identity": asdict(member.identity),
                        "desktop": actor,
                    }
                )
                if evidence is None:
                    raise HubError(ErrorCode.STORAGE_CORRUPT)
                value = GuardAssociation(
                    pair.pair_id,
                    member.identity,
                    member.source_key,
                    member.generation,
                    actor,
                    self.configuration,
                    evidence,
                    observation.observed_at,
                )
                try:

                    async def save(v: GuardAssociation = value, p: Pair = pair) -> GuardAssociation:
                        if self.inventory.latest != observation:
                            raise HubError(ErrorCode.STALE_DECISION)
                        saved = await self.catalog.associate(v, p.revision)
                        if self.inventory.latest != observation:
                            await self.catalog.invalidate(p.pair_id, saved.revision)
                            raise HubError(ErrorCode.STALE_DECISION)
                        return saved

                    await self.hub.change(ProjectKey("legacy-guards"), save)
                except HubError as exc:
                    if exc.code not in (
                        ErrorCode.STALE_DECISION,
                        ErrorCode.PROJECT_AMBIGUOUS,
                        ErrorCode.RUNTIME_IDENTITY_UNVERIFIED,
                    ):
                        raise
                    self.resolution_issues[pair.pair_id] = "legacy_association_conflict"

    async def desktop(self, pair: Pair) -> str | None:
        facts = next((b for b in await self.catalog.bindings() if b.pair_id == pair.pair_id), None)
        return binding_desktop(facts, self.configuration) if facts else None

    async def pristine(self, pair: Pair) -> bool:
        facts = next((b for b in await self.catalog.bindings() if b.pair_id == pair.pair_id), None)
        return bool(facts and facts.proposal)

    async def blockers(self, event: HookEvent) -> tuple[str, ...]:
        facts = await self.catalog.bindings()
        unbound: list[str] = []
        if event.endpoint == "claude" and event.desktop_id is None and self.clients is not None:
            for fact in facts:
                actor = binding_desktop(fact, self.configuration)
                if actor is None or fact.proposal:
                    continue
                try:
                    current = await self.clients.claude_desktop(actor)
                    if (
                        current.project.desktop_id == actor
                        and current.identity.session_id != event.session_id
                    ):
                        unbound.append(actor)
                except HubError, OSError, ValueError:
                    pass
        ids = blocking_pairs(
            facts,
            NativeIdentity(event.endpoint, event.session_id),
            event.desktop_id,
            self.configuration,
            tuple(unbound),
        )
        if ids:
            check = LegacyCheck(self.hub.ids.new(), event.scope_id, ids, self.hub.clock.now())
            self.checks.pop(event.scope_id, None)
            self.checks[event.scope_id] = check
            while len(self.checks) > 64:
                self.checks.pop(next(iter(self.checks)))
        return ids

    async def retire(self, pair_id: str, revision: int, guard_revision: int) -> Pair:
        async with self.operation_lock:
            pair = await self.pairs.pair(pair_id)

            async def write() -> Pair:
                return await self.catalog.retire(
                    pair_id, revision, guard_revision, self.hub.clock.now()
                )

            value = await self.hub.change(
                (ProjectKey("legacy-guards"), pair.left.lock_key, pair.right.lock_key), write
            )
            self.hub._log("legacy_pair_retired", pair_id=pair_id)
            return value
