"""User-triggered mode-A coordination; never submit a native business prompt."""

import asyncio
from dataclasses import replace

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.gating import TitleState
from agent_context_hub.domain.inventory import InventoryMember, inventory_scope
from agent_context_hub.domain.native_hooks import (
    CurrentClient,
    HookEvent,
    HookObservation,
    HookReply,
)
from agent_context_hub.domain.projects import matching_projects
from agent_context_hub.domain.sync import Pair

from .inventory import InventoryService
from .native_identity import NativeIdentityService
from .sync import SyncService


class NativeFlow:
    def __init__(
        self, native: NativeIdentityService, sync: SyncService, inventory: InventoryService
    ) -> None:
        self.native, self.sync, self.inventory = native, sync, inventory
        self._lock = asyncio.Lock()
        self._opened: dict[tuple[str, str], str] = {}
        self._event_id = ""
        self._panel_opened_at: float | None = None
        self.last_results: dict[str, HookReply] = {}

    @staticmethod
    def desktop(pair: Pair) -> str | None:
        membership = (
            pair.left_project if pair.left.identity.endpoint == "claude" else pair.right_project
        )
        return pair.claude_desktop_id or (membership.desktop_id if membership else None)

    def _blocked(
        self,
        reason: str,
        subject: str = "",
        revision: int = 0,
        *,
        pair_id: str | None = None,
        delivery_id: str | None = None,
    ) -> HookReply:
        key = subject, reason
        requested = bool(subject) and self._opened.get(key) != self._event_id
        now = self.sync.hub.clock.now()
        opened = requested and (
            self._panel_opened_at is None
            or now < self._panel_opened_at
            or now - self._panel_opened_at >= 30
        )
        if requested:
            self._opened[key] = self._event_id
        if opened:
            self._panel_opened_at = now
        return HookReply(
            False,
            reason,
            opened,
            pair_id,
            delivery_id,
            subject_revision=revision if subject and revision > 0 else None,
        )

    async def _members(self) -> tuple[InventoryMember, ...]:
        if any(not scope.identities for scope in self.native.scopes):
            found = await self.inventory.refresh()
            if not found.complete:
                raise HubError(ErrorCode.INDEX_UNAVAILABLE)
            return tuple(m for m in found.members if self._enabled(m))
        # An explicit installation identity list defines the entire enabled scope.
        # This is not promoted to a claim of completeness for either whole client.
        result = []
        for scope in self.native.scopes:
            for identity in scope.identities:
                current = await self.native.clients.identify(scope.endpoint, identity)
                if current.project.kind == "unknown" or current.title_state == TitleState.UNKNOWN:
                    raise HubError(ErrorCode.INDEX_UNAVAILABLE)
                member = InventoryMember(
                    current.identity, current.title, current.title_state, current.project
                )
                if self._enabled(member):
                    result.append(member)
                else:
                    raise HubError(ErrorCode.PROJECT_CHANGED)
        return tuple(dict.fromkeys(result))

    def _enabled(self, member: InventoryMember) -> bool:
        actor = (
            member.project.desktop_id
            if member.identity.endpoint == "claude"
            else member.identity.session_id
        )
        return any(
            scope.endpoint == member.identity.endpoint
            and scope.project == inventory_scope(member.project)
            and (not scope.identities or actor in scope.identities)
            for scope in self.native.scopes
        )

    async def check_binding(self, pair: Pair) -> None:
        members = await self._members()
        rejected = [p for p in await self.sync.catalog.pairs() if p.state == "rejected"]
        for own, peer, project in (
            (pair.left, pair.right, pair.left_project),
            (pair.right, pair.left, pair.right_project),
        ):
            if project is None:
                raise HubError(ErrorCode.PROJECT_UNKNOWN)
            candidates = [
                m
                for m in members
                if m.identity.endpoint == own.identity.endpoint
                and m.title
                and m.title.strip() == pair.title
                and matching_projects(project, m.project)
                and not any(
                    {p.left.identity, p.right.identity} == {m.identity, peer.identity}
                    for p in rejected
                )
            ]
            if len(candidates) != 1:
                raise HubError(ErrorCode.PROJECT_AMBIGUOUS)
            if candidates[0].identity != own.identity or candidates[0].project != project:
                raise HubError(ErrorCode.PROJECT_CHANGED)

    async def _snapshot_for(self, peer: InventoryMember) -> str:
        actor = (
            peer.project.desktop_id
            if peer.identity.endpoint == "claude"
            else peer.identity.session_id
        )
        observation = await self.native.catalog.latest(peer.identity.endpoint, actor or "")
        if observation is not None:
            self.native._registered(observation)
            if observation.native_id != peer.identity.session_id:
                raise HubError(ErrorCode.RUNTIME_IDENTITY_CHANGED)
            manifest = await self.sync.archives.archive_selected(observation.transcript_path)
            if manifest.source.identity != peer.identity:
                raise HubError(ErrorCode.RUNTIME_IDENTITY_CHANGED)
            return manifest.snapshot_id
        # Existing explicit archive selections are also a user-authorized source location.
        selected = [
            s for s in await self.sync.archives.selected() if s.source.identity == peer.identity
        ]
        if len(selected) != 1:
            raise HubError(ErrorCode.RUNTIME_IDENTITY_REQUIRED)
        return (
            await self.sync.archives.archive_selected(selected[0].source.source_locator)
        ).snapshot_id

    async def _existing(self, event: HookEvent) -> Pair | None:
        pairs = await self.sync.catalog.pairs()
        matches = [
            p
            for p in pairs
            if p.state != "rejected"
            and (
                any(
                    (m.identity.endpoint, m.identity.session_id)
                    == (event.endpoint, event.session_id)
                    for m in (p.left, p.right)
                )
                or event.endpoint == "claude"
                and event.desktop_id is not None
                and self.desktop(p) == event.desktop_id
            )
        ]
        if len(matches) > 1:
            raise HubError(ErrorCode.PROJECT_AMBIGUOUS)
        if (
            not matches
            and event.endpoint == "claude"
            and any(p.state != "rejected" and self.desktop(p) is None for p in pairs)
        ):
            # An old binding without a desktop identity cannot exclude a rotated log.
            raise HubError(ErrorCode.RUNTIME_IDENTITY_REQUIRED)
        return matches[0] if matches else None

    async def _paired(self, pair: Pair, event: HookEvent) -> HookReply:
        side = "left" if pair.left.identity.endpoint == event.endpoint else "right"
        if pair.member(side).identity.session_id != event.session_id:

            async def pause() -> None:
                if pair.issue != ErrorCode.RUNTIME_IDENTITY_CHANGED.value:
                    await self.sync.catalog.save(
                        replace(
                            pair,
                            issue=ErrorCode.RUNTIME_IDENTITY_CHANGED.value,
                            revision=pair.revision + 1,
                        ),
                        pair.revision,
                    )

            await self.sync.hub.change((pair.left.lock_key, pair.right.lock_key), pause)
            return self._blocked(
                "runtime_identity_changed", pair.pair_id, pair.revision, pair_id=pair.pair_id
            )
        if pair.state == "proposed":
            return self._blocked(
                "pairing_pending", pair.pair_id, pair.revision, pair_id=pair.pair_id
            )
        if pair.issue:
            return self._blocked(pair.issue, pair.pair_id, pair.revision, pair_id=pair.pair_id)
        for batch in await self.sync.catalog.deliveries(pair.pair_id):
            if batch.status not in ("confirmed", "superseded") and batch.side != side:
                return self._blocked(
                    "peer_delivery_pending",
                    batch.delivery_id,
                    batch.revision,
                    pair_id=pair.pair_id,
                    delivery_id=batch.delivery_id,
                )
            if batch.status in ("offered", "receiving", "partial", "delivery_unknown"):
                batch = await self.sync.reconcile(batch.delivery_id)
                if batch.status != "confirmed":
                    # Refresh only the identity proof, preserving the body, unknown state
                    # and receipt ranges. Retrying a read remains a panel decision.
                    renewed = await self.sync.prepare(pair.pair_id, side)
                    if renewed is None or renewed.delivery_id != batch.delivery_id:
                        raise HubError(ErrorCode.STALE_DECISION)
                    return self._blocked(
                        "delivery_unknown",
                        batch.delivery_id,
                        renewed.revision,
                        pair_id=pair.pair_id,
                        delivery_id=batch.delivery_id,
                    )
        prepared = await self.sync.prepare(pair.pair_id, side)
        if prepared is None:
            return HookReply(True, "ready", pair_id=pair.pair_id)
        batch = prepared
        if batch.status != "prepared":
            return self._blocked(
                batch.status,
                batch.delivery_id,
                batch.revision,
                pair_id=pair.pair_id,
                delivery_id=batch.delivery_id,
            )
        return HookReply(
            True,
            "read_required",
            pair_id=pair.pair_id,
            delivery_id=batch.delivery_id,
            target_session=batch.target.session_id,
        )

    async def _new(self, current: CurrentClient, observation: HookObservation) -> HookReply:
        members = await self._members()
        if current.title_state == TitleState.UNNAMED:
            return HookReply(True, "unrelated")
        if current.title_state == TitleState.UNKNOWN or not current.title:
            return HookReply(False, "title_unknown")
        peers = [
            m
            for m in members
            if m.identity.endpoint != current.identity.endpoint
            and m.title
            and m.title.strip() == current.title.strip()
            and matching_projects(current.project, m.project)
        ]
        rejected = [p for p in await self.sync.catalog.pairs() if p.state == "rejected"]
        peers = [
            m
            for m in peers
            if not any(
                {p.left.identity, p.right.identity} == {current.identity, m.identity}
                for p in rejected
            )
        ]
        if not peers:
            return HookReply(True, "unrelated")
        same_side = [
            m
            for m in members
            if m.identity.endpoint == current.identity.endpoint
            and m.title
            and m.title.strip() == current.title.strip()
            and matching_projects(current.project, m.project)
        ]
        if len(peers) != 1 or len(same_side) != 1:
            raise HubError(ErrorCode.PROJECT_AMBIGUOUS)
        peer_snapshot = await self._snapshot_for(peers[0])
        own_snapshot = await self.sync.archives.archive_selected(observation.transcript_path)
        if own_snapshot.source.identity != current.identity:
            raise HubError(ErrorCode.RUNTIME_IDENTITY_CHANGED)
        c, h = (
            (own_snapshot.snapshot_id, peer_snapshot)
            if current.identity.endpoint == "codex"
            else (peer_snapshot, own_snapshot.snapshot_id)
        )
        pair = await self.sync.propose(c, h)
        return self._blocked("pairing_pending", pair.pair_id, pair.revision, pair_id=pair.pair_id)

    async def handle(self, event: HookEvent) -> HookReply:
        async with self._lock:
            self._event_id = event.event_id
            pair: Pair | None = None
            try:
                observation = await self.native.observe(event)
                if observation is None:
                    return HookReply(True, "outside_scope")
                current = await self.native.clients.peek(event)
                pair = await self._existing(event)
                result = (
                    await self._paired(pair, event)
                    if pair
                    else await self._new(current, observation)
                )
            except HubError as exc:
                result = (
                    self._blocked(exc.code.value, pair.pair_id, pair.revision, pair_id=pair.pair_id)
                    if pair
                    else HookReply(False, exc.code.value)
                )
            self.last_results[event.scope_id] = result
            return result
