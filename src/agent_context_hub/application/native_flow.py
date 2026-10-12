"""User-triggered mode-A coordination; never submit a native business prompt."""

import asyncio
from dataclasses import replace

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.gating import TitleState
from agent_context_hub.domain.inventory import InventoryMember
from agent_context_hub.domain.inventory_types import ExcludedCandidate
from agent_context_hub.domain.legacy import legacy, terminal
from agent_context_hub.domain.native_hooks import (
    CurrentClient,
    HookEvent,
    HookObservation,
    HookReply,
)
from agent_context_hub.domain.native_limits import TRIGGER_SECONDS
from agent_context_hub.domain.sync import Pair

from .inventory import InventoryObservation, InventoryService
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
        self._inventory_check_id: str | None = None
        self.trigger_seconds = TRIGGER_SECONDS
        self._active: asyncio.Task[HookReply] | None = None
        self._deadline: float | None = None
        self._closing = False
        self._result_versions: dict[str, int] = {}

    def _check_deadline(self) -> None:
        if self._deadline is not None and asyncio.get_running_loop().time() >= self._deadline:
            raise HubError(ErrorCode.NATIVE_TRIGGER_TIMEOUT)

    async def close(self) -> None:
        self._closing = True
        if self._active is not None:
            await asyncio.gather(self._active, return_exceptions=True)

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
            inventory_check_id=self._inventory_check_id,
        )

    async def _members(self) -> InventoryObservation:
        if self.native.legacy is not None:
            previous = self.native.legacy.last_observation
            if (
                previous is not None
                and self.inventory.latest == previous
                and (0 <= self.sync.hub.clock.now() - previous.observed_at < 1)
            ):
                return previous
        return await self.inventory.capture()

    async def _excluded(self) -> tuple[ExcludedCandidate, ...]:
        return tuple(
            ExcludedCandidate(p.left.identity, p.right.identity, p.title)
            for p in await self.sync.catalog.pairs()
            if p.state == "rejected"
        )

    async def check_binding(self, pair: Pair) -> None:
        observation = await self._members()
        excluded = await self._excluded()
        for own, peer, project in (
            (pair.left, pair.right, pair.left_project),
            (pair.right, pair.left, pair.right_project),
        ):
            if project is None:
                raise HubError(ErrorCode.PROJECT_UNKNOWN)
            actor = (
                project.desktop_id if own.identity.endpoint == "claude" else own.identity.session_id
            )
            if actor is None:
                raise HubError(ErrorCode.RUNTIME_IDENTITY_REQUIRED)
            current = await self.native.clients.identify(own.identity.endpoint, actor)
            if current.identity != own.identity:
                raise HubError(ErrorCode.RUNTIME_IDENTITY_CHANGED)
            if current.project.kind != "unknown" and current.project != project:
                raise HubError(ErrorCode.PROJECT_CHANGED)
            if (
                current.title_state == TitleState.KNOWN
                and (current.title or "").strip() != pair.title
            ):
                raise HubError(ErrorCode.TARGET_CHANGED)
            checked = self.inventory.assess(
                observation,
                InventoryMember(
                    current.identity, current.title, current.title_state, current.project
                ),
                self.native.scopes,
                excluded,
                scope_id="binding:" + pair.pair_id,
                pair_id=pair.pair_id,
            )
            if checked.decision.kind == "unrelated":
                raise HubError(ErrorCode.PROJECT_CHANGED)
            if checked.decision.kind != "unique":
                raise HubError(ErrorCode(checked.decision.reason))
            if checked.decision.candidates[0].identity != peer.identity:
                raise HubError(ErrorCode.PROJECT_CHANGED)

    async def _snapshot_for(self, peer: InventoryMember) -> str:
        if peer.identity is None:
            raise HubError(ErrorCode.CANDIDATE_UNVERIFIED)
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
        resolved = (
            {p.pair_id: await self.native.legacy.desktop(p) for p in pairs if legacy(p)}
            if self.native.legacy is not None
            else {}
        )
        matches = [
            p
            for p in pairs
            if not terminal(p)
            and (
                any(
                    (m.identity.endpoint, m.identity.session_id)
                    == (event.endpoint, event.session_id)
                    for m in (p.left, p.right)
                )
                or event.endpoint == "claude"
                and event.desktop_id is not None
                and (self.desktop(p) or resolved.get(p.pair_id)) == event.desktop_id
            )
        ]
        if len(matches) > 1:
            raise HubError(ErrorCode.PROJECT_AMBIGUOUS)
        if (
            not matches
            and event.endpoint == "claude"
            and self.native.legacy is None
            and any(not terminal(p) and self.desktop(p) is None for p in pairs)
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
        if current.title_state == TitleState.UNNAMED:
            return HookReply(True, "unrelated")
        if current.title_state == TitleState.UNKNOWN or not current.title:
            return HookReply(False, "title_unknown")
        checked = self.inventory.assess(
            await self._members(),
            InventoryMember(current.identity, current.title, current.title_state, current.project),
            self.native.scopes,
            await self._excluded(),
            scope_id=observation.scope_id,
        )
        self._check_deadline()
        self._inventory_check_id = checked.diagnosis_id
        decision = checked.decision
        if decision.kind == "unrelated":
            return HookReply(True, "unrelated")
        if decision.kind != "unique":
            return self._blocked(decision.reason, "inventory:" + observation.scope_id)
        # Once archival starts, finish this bounded proposal workflow under its
        # existing owner. Stopping after the first long capture would repeat that
        # same full verification forever on retry. The HTTP deadline still blocks
        # and discards a late reply; only an unconfirmed proposal may be persisted.
        peer_snapshot = await self._snapshot_for(decision.candidates[0])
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
        version = self._result_versions.get(event.scope_id, 0) + 1
        self._result_versions[event.scope_id] = version

        def publish(result: HookReply) -> None:
            if self._result_versions[event.scope_id] == version:
                self.last_results[event.scope_id] = result

        # Do not cancel an authoritative mutation or release its owning locks.
        # Keep at most one in-flight operation and discard its late reply.
        if self._closing:
            result = HookReply(False, ErrorCode.SERVICE_UNAVAILABLE.value)
        elif self._active is not None and not self._active.done():
            result = HookReply(False, ErrorCode.NATIVE_TRIGGER_BUSY.value)
        else:
            self._deadline = asyncio.get_running_loop().time() + self.trigger_seconds
            task = asyncio.create_task(self._handle(event))
            self._active = task

            def finished(done: asyncio.Task[HookReply]) -> None:
                if not done.cancelled():
                    done.exception()

            task.add_done_callback(finished)
            try:
                done, _ = await asyncio.wait((task,), timeout=self.trigger_seconds)
            except asyncio.CancelledError:
                self._deadline = asyncio.get_running_loop().time()
                publish(HookReply(False, ErrorCode.NATIVE_TRIGGER_TIMEOUT.value))
                raise
            result = (
                task.result()
                if done and asyncio.get_running_loop().time() < self._deadline
                else HookReply(False, ErrorCode.NATIVE_TRIGGER_TIMEOUT.value)
            )
        publish(result)
        return result

    async def _handle(self, event: HookEvent) -> HookReply:
        async with self._lock:
            self._event_id = event.event_id
            self._inventory_check_id = None
            pair: Pair | None = None
            try:
                observation = await self.native.observe(event)
                self._check_deadline()
                if observation is None:
                    result = HookReply(True, "outside_scope")
                else:
                    current = await self.native.clients.peek(event)
                    self._check_deadline()
                    pair = await self._existing(event)
                    self._check_deadline()
                    result = (
                        await self._paired(pair, event)
                        if pair
                        else await self._new(current, observation)
                    )
                    self._check_deadline()
            except HubError as exc:
                result = (
                    self._blocked(exc.code.value, pair.pair_id, pair.revision, pair_id=pair.pair_id)
                    if pair
                    else HookReply(False, exc.code.value)
                )
            if result.reason == "legacy_pair_unresolved" and self.native.legacy is not None:
                check = self.native.legacy.checks.get(event.scope_id)
                if check is not None:
                    blocked = self._blocked(result.reason, "legacy:" + event.scope_id)
                    result = replace(
                        blocked,
                        legacy_check_id=check.check_id,
                        legacy_pair_ids=check.pair_ids[:16],
                        legacy_total=len(check.pair_ids),
                    )
            return result
