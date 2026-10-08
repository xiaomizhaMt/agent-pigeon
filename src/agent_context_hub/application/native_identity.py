"""Registered local-hook observations, checked against current client metadata.

Only the receiving endpoint needs a fresh hook event. A prior Claude event establishes
the desktop identity, while current metadata must still map it to the bound log.
Body confirmation continues to require independent native tool-call/result evidence.
"""

from dataclasses import replace

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.gating import TitleState
from agent_context_hub.domain.inventory import inventory_scope
from agent_context_hub.domain.legacy import legacy, terminal
from agent_context_hub.domain.native_hooks import (
    HookAuthorization,
    HookEvent,
    HookObservation,
    HookScope,
)
from agent_context_hub.domain.runtime_identity import RuntimeAuthorization
from agent_context_hub.domain.sync import Delivery, Pair

from .archives import ArchiveService
from .legacy import LegacyService
from .native_ports import CurrentClients, HookCatalog
from .service import HubService
from .sync_ports import SyncCatalog


class NativeIdentityService:
    def __init__(
        self,
        hub: HubService,
        archives: ArchiveService,
        pairs: SyncCatalog,
        catalog: HookCatalog,
        clients: CurrentClients,
        scopes: tuple[HookScope, ...],
        instance_id: str,
    ) -> None:
        self.hub, self.archives, self.pairs = hub, archives, pairs
        self.catalog, self.clients, self.scopes = catalog, clients, scopes
        self.instance_id = instance_id
        self.legacy: LegacyService | None = None

    def scope(self, scope_id: str) -> HookScope:
        value = next((s for s in self.scopes if s.scope_id == scope_id), None)
        if value is None:
            raise HubError(ErrorCode.CONFIGURATION)
        return value

    async def _outside_is_unbound(self, event: HookEvent) -> bool:
        if self.legacy is not None and await self.legacy.blockers(event):
            raise HubError(ErrorCode.LEGACY_PAIR_UNRESOLVED)
        for pair in await self.pairs.pairs():
            if terminal(pair):
                continue
            if any(
                (member.identity.endpoint, member.identity.session_id)
                == (event.endpoint, event.session_id)
                for member in (pair.left, pair.right)
            ):
                return False
            if event.endpoint == "claude":
                project = (
                    pair.left_project
                    if pair.left.identity.endpoint == "claude"
                    else pair.right_project
                )
                desktop = pair.claude_desktop_id or (project.desktop_id if project else None)
                if legacy(pair) and self.legacy is not None:
                    desktop = await self.legacy.desktop(pair)
                    if desktop is None and await self.legacy.pristine(pair):
                        continue
                if desktop is None or desktop == event.desktop_id:
                    return False
                if event.desktop_id is None:
                    current = await self.clients.claude_desktop(desktop)
                    if current.identity.session_id == event.session_id:
                        return False
        return True

    async def observe(self, event: HookEvent, *, capture: bool = False) -> HookObservation | None:
        scope = self.scope(event.scope_id)
        actor = event.desktop_id if event.endpoint == "claude" else event.session_id
        if event.endpoint != scope.endpoint:
            return None
        if self.legacy is not None and (
            not scope.identities or actor in scope.identities or actor is None
        ):
            await self.legacy.resolve()
            if await self.legacy.blockers(event):
                raise HubError(ErrorCode.LEGACY_PAIR_UNRESOLVED)
        if actor is None:
            if event.log_id is not None and event.log_id != event.session_id:
                raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED)
            if await self._outside_is_unbound(event):
                return None
            raise HubError(ErrorCode.RUNTIME_IDENTITY_REQUIRED)
        if scope.identities and actor not in scope.identities:
            if any(
                not terminal(p)
                and any(
                    (m.identity.endpoint, m.identity.session_id)
                    == (event.endpoint, event.session_id)
                    for m in (p.left, p.right)
                )
                for p in await self.pairs.pairs()
            ):
                raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED)
            return None
        # Determine installation scope from client metadata before checking the source
        # locator. An unrelated project's log need not be in the approved archive roots.
        current = await self.clients.identify(event.endpoint, actor)
        if (
            (current.identity.endpoint, current.identity.session_id)
            != (event.endpoint, event.session_id)
            or event.endpoint == "claude"
            and (event.log_id != event.session_id or current.project.desktop_id != actor)
        ):
            raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED)
        if current.project.kind == "unknown":
            raise HubError(ErrorCode.PROJECT_UNKNOWN)
        if inventory_scope(current.project) != scope.project:
            if await self._outside_is_unbound(event):
                return None
            raise HubError(ErrorCode.PROJECT_CHANGED)
        inspected = await self.clients.inspect(event) if capture else await self.clients.peek(event)
        if inspected.identity != current.identity or inspected.project != current.project:
            raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED)
        current = inspected
        if current.source is None:
            raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED)
        source_key = self.archives.sources.source_key(current.source)
        try:
            previous = await self.catalog.observation(event.event_id)
        except HubError as exc:
            if exc.code != ErrorCode.NOT_FOUND:
                raise
        else:
            if (
                previous.instance_id,
                previous.scope_id,
                previous.endpoint,
                previous.native_id,
                previous.desktop_id,
                previous.source_key,
                previous.transcript_path,
            ) != (
                self.instance_id,
                scope.scope_id,
                event.endpoint,
                event.session_id,
                event.desktop_id,
                source_key,
                current.source.source_locator,
            ):
                raise HubError(ErrorCode.STALE_DECISION)
            return previous  # A retried transport never renews the original event's age.
        snapshot = (
            await self.archives.archive_selected(current.source.source_locator) if capture else None
        )
        if snapshot is not None and snapshot.source.identity != current.identity:
            raise HubError(ErrorCode.RUNTIME_IDENTITY_CHANGED)
        observation = HookObservation(
            event.event_id,
            self.instance_id,
            scope.scope_id,
            event.endpoint,
            event.session_id,
            event.desktop_id,
            source_key,
            snapshot.source_generation if snapshot else None,
            snapshot.snapshot_id if snapshot else None,
            current.project.workspace_key,
            self.hub.clock.now(),
            current.source.source_locator,
        )
        await self.catalog.observe(observation)
        try:
            counts = await self.catalog.cleanup(self.hub.clock.now())
            if any(counts.values()):
                self.hub._log("identity_retention_cleaned", **counts)
        except HubError:
            self.hub._log("identity_retention_failed")
        self.hub._log(
            "native_hook_observed",
            observation_id=observation.observation_id,
            endpoint=event.endpoint,
        )
        return observation

    def _fresh(self, observation: HookObservation) -> None:
        if observation.instance_id != self.instance_id or not (
            0 <= self.hub.clock.now() - observation.observed_at < 300
        ):
            raise HubError(ErrorCode.RUNTIME_IDENTITY_REQUIRED)
        self._registered(observation)

    def _registered(self, observation: HookObservation) -> HookScope:
        scope = self.scope(observation.scope_id)
        actor = (
            observation.desktop_id if observation.endpoint == "claude" else observation.native_id
        )
        if scope.endpoint != observation.endpoint or (
            scope.identities and actor not in scope.identities
        ):
            raise HubError(ErrorCode.RUNTIME_IDENTITY_REQUIRED)
        return scope

    async def _desktop(self, pair: Pair) -> tuple[str, str]:
        member = pair.left if pair.left.identity.endpoint == "claude" else pair.right
        project = (
            pair.left_project if pair.left.identity.endpoint == "claude" else pair.right_project
        )
        desktop = pair.claude_desktop_id or (project.desktop_id if project else None)
        if desktop is None:
            raise HubError(ErrorCode.RUNTIME_IDENTITY_REQUIRED)
        previous = await self.catalog.latest("claude", desktop)
        if previous is None:
            raise HubError(ErrorCode.RUNTIME_IDENTITY_REQUIRED)
        scope = self._registered(previous)
        current = await self.clients.claude_desktop(desktop)
        if current.identity != member.identity:
            if pair.state == "active" and pair.issue != ErrorCode.RUNTIME_IDENTITY_CHANGED.value:
                await self.pairs.save(
                    replace(
                        pair,
                        issue=ErrorCode.RUNTIME_IDENTITY_CHANGED.value,
                        revision=pair.revision + 1,
                    ),
                    pair.revision,
                )
            raise HubError(ErrorCode.RUNTIME_IDENTITY_CHANGED)
        if current.project.kind == "unknown":
            raise HubError(ErrorCode.PROJECT_UNKNOWN)
        codex_member = pair.left if pair.left.identity.endpoint == "codex" else pair.right
        codex_project = (
            pair.left_project if pair.left.identity.endpoint == "codex" else pair.right_project
        )
        codex = await self.clients.identify("codex", codex_member.identity.session_id)
        if codex.project.kind == "unknown":
            raise HubError(ErrorCode.PROJECT_UNKNOWN)
        if codex.identity != codex_member.identity or codex.project != codex_project:
            raise HubError(ErrorCode.PROJECT_CHANGED)
        if (
            current.title_state != TitleState.KNOWN
            or codex.title_state != TitleState.KNOWN
            or not current.title
            or not codex.title
            or current.title.strip() != codex.title.strip()
        ):
            raise HubError(ErrorCode.TARGET_CHANGED)
        if (
            current.project != project
            or inventory_scope(current.project) != scope.project
            or previous.workspace_key != member.workspace_key
            or previous.native_id != member.identity.session_id
            or previous.source_key != member.source_key
            or (
                previous.source_generation is not None
                and previous.source_generation != member.generation
            )
        ):
            raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED)
        return desktop, current.identity.session_id

    async def authorize(
        self,
        pair: Pair,
        purpose: str,
        side: str | None = None,
    ) -> RuntimeAuthorization | None:
        if not self.scopes:
            return None
        if purpose not in ("bind", "prepare", "ack"):
            raise HubError(ErrorCode.INVALID_INPUT)
        if pair.issue == ErrorCode.RUNTIME_IDENTITY_CHANGED.value:
            raise HubError(ErrorCode.RUNTIME_IDENTITY_CHANGED)
        target_side = side or ("left" if pair.left.identity.endpoint == "claude" else "right")
        target = pair.member(target_side)
        project = pair.left_project if target_side == "left" else pair.right_project
        identity = (
            pair.claude_desktop_id or (project.desktop_id if project else None)
            if target.identity.endpoint == "claude"
            else target.identity.session_id
        )
        observation = await self.catalog.latest(target.identity.endpoint, identity or "")
        if observation is None:
            return None  # Explicit P3 collection remains a separate available path.
        self._fresh(observation)
        scope = self._registered(observation)
        if project is None or inventory_scope(project) != scope.project:
            raise HubError(ErrorCode.PROJECT_CHANGED)
        if (
            observation.native_id != target.identity.session_id
            or observation.source_key != target.source_key
            or (
                observation.source_generation is not None
                and observation.source_generation != target.generation
            )
        ):
            raise HubError(ErrorCode.RUNTIME_IDENTITY_CHANGED)
        desktop, native = await self._desktop(pair)
        now = self.hub.clock.now()
        proof = HookAuthorization(
            self.hub.ids.new(),
            self.instance_id,
            pair.pair_id,
            purpose,
            target_side,
            observation.observation_id,
            target.identity,
            target.generation,
            desktop,
            native,
            now,
            min(now + 300, observation.observed_at + 300),
        )
        await self.catalog.authorize(proof)
        return RuntimeAuthorization("hook:" + proof.authorization_id, desktop)

    async def authorize_batch(self, pair: Pair, delivery: Delivery) -> None:
        identifier = delivery.identity_probe_id or ""
        if not identifier.startswith("hook:"):
            raise HubError(ErrorCode.RUNTIME_IDENTITY_REQUIRED)
        proof = await self.catalog.authorization(identifier[5:])
        if (
            proof.instance_id != self.instance_id
            or not proof.issued_at <= self.hub.clock.now() < proof.expires_at
            or proof.pair_id != pair.pair_id
            or proof.purpose != "prepare"
            or proof.target_side != delivery.side
            or proof.target != delivery.target
            or proof.target_generation != delivery.target_generation
        ):
            raise HubError(ErrorCode.RUNTIME_IDENTITY_REQUIRED)
        observation = await self.catalog.observation(proof.observation_id)
        self._fresh(observation)
        scope = self._registered(observation)
        project = pair.left_project if delivery.side == "left" else pair.right_project
        if project is None or inventory_scope(project) != scope.project:
            raise HubError(ErrorCode.PROJECT_CHANGED)
        desktop, native = await self._desktop(pair)
        if (desktop, native) != (proof.claude_desktop_id, proof.claude_native_id):
            raise HubError(ErrorCode.RUNTIME_IDENTITY_CHANGED)
