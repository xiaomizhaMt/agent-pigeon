"""Panel-owned membership and binding; volatile, process-bound receiver leases."""

import asyncio
from dataclasses import replace

from agent_context_hub.domain.errors import ErrorCode as E
from agent_context_hub.domain.errors import HubError
from agent_context_hub.domain.message_tasks import DispatchContext
from agent_context_hub.domain.messaging import (
    CodexCaller,
    MessageBinding,
    ReceiverLease,
    authorize_binding,
    digest,
)
from agent_context_hub.domain.messaging_peers import (
    PEER_TTL,
    PREVIEW_TTL,
    BindingPreview,
    JoinCandidate,
    JoinPreview,
    MemberApproval,
    PeerDescriptor,
    ReceiverSnapshot,
)

from .peer_ports import LeaseDigests, PeerCatalog, PeerMetadata
from .ports import Clock, Identifiers


class MessagingPeers:
    def __init__(
        self,
        catalog: PeerCatalog,
        metadata: PeerMetadata,
        clock: Clock,
        ids: Identifiers,
        digests: LeaseDigests,
        instance_id: str,
    ) -> None:
        self.catalog, self.metadata, self.clock = catalog, metadata, clock
        self.ids, self.digests, self.instance_id = ids, digests, instance_id
        self._lock = asyncio.Lock()
        self._candidates: dict[str, JoinCandidate] = {}
        self._hashes: dict[str, str] = {}
        self._leases: dict[str, ReceiverLease] = {}
        self._join_previews: dict[str, JoinPreview] = {}
        self._binding_previews: dict[str, BindingPreview] = {}

    def _invalidate(self, desktop_id: str) -> None:
        self._leases = {
            k: v for k, v in self._leases.items() if v.receiver.desktop_id != desktop_id
        }

    def _prune(self) -> None:
        now = self.clock.now()
        self._join_previews = {k: v for k, v in self._join_previews.items() if now < v.expires_at}
        self._binding_previews = {
            k: v for k, v in self._binding_previews.items() if now < v.expires_at
        }
        for candidate in tuple(self._candidates.values()):
            if not candidate.fresh(now):
                self._invalidate(candidate.peer.actor_id)
        self._leases = {k: v for k, v in self._leases.items() if now < v.expires_at}

    def _candidate(self, candidate_id: str) -> JoinCandidate:
        found = next((v for v in self._candidates.values() if v.candidate_id == candidate_id), None)
        if found is None or not found.fresh(self.clock.now()):
            raise HubError(E.RECEIVER_OFFLINE)
        return found

    async def _current(self, peer: PeerDescriptor) -> PeerDescriptor:
        current = await self.metadata.identify(peer.endpoint, peer.actor_id)
        if not peer.same_identity(current):
            self._invalidate(peer.actor_id)
            raise HubError(E.RUNTIME_IDENTITY_CHANGED)
        return current

    async def offer_codex(self, caller: CodexCaller) -> JoinCandidate:
        peer = await self.metadata.identify("codex", caller.thread_id)
        async with self._lock:
            self._prune()
            old = self._candidates.get(peer.key)
            if old is None and len(self._candidates) >= 256:
                # Only expired offers can be discarded; never evict an online peer.
                self._candidates = {
                    k: v for k, v in self._candidates.items() if v.fresh(self.clock.now())
                }
                if len(self._candidates) >= 256:
                    raise HubError(E.CAPACITY_CONFIRMATION)
            candidate = JoinCandidate(
                old.candidate_id if old and old.peer.same_identity(peer) else self.ids.new(),
                peer,
                self.clock.now(),
            )
            self._candidates[peer.key] = candidate
            return candidate

    async def receiver_seen(
        self,
        snapshot: ReceiverSnapshot,
        token_sha256: str,
    ) -> tuple[JoinCandidate, tuple[ReceiverLease, ...]]:
        """snapshot is produced by the OS/metadata verifier, never the HTTP body."""
        if snapshot.peer.endpoint != "claude" or not digest(token_sha256):
            raise HubError(E.RUNTIME_IDENTITY_UNVERIFIED)
        async with self._lock:
            self._prune()
            key = snapshot.peer.key
            old = self._candidates.get(key)
            if (
                old
                and old.receiver
                and old.receiver.runtime.generation == snapshot.runtime.generation
            ):
                if self._hashes.get(key) != token_sha256:
                    raise HubError(E.AUTHENTICATION)
                if old.receiver.runtime != snapshot.runtime or not old.peer.same_identity(
                    snapshot.peer
                ):
                    self._invalidate(snapshot.peer.actor_id)
                    self._candidates.pop(key)
                    raise HubError(E.RUNTIME_IDENTITY_CHANGED)
            else:
                self._invalidate(snapshot.peer.actor_id)
                old = None
            if old is None and key not in self._candidates and len(self._candidates) >= 256:
                raise HubError(E.CAPACITY_CONFIRMATION)
            candidate = JoinCandidate(
                old.candidate_id if old else self.ids.new(),
                snapshot.peer,
                self.clock.now(),
                snapshot,
            )
            self._candidates[key], self._hashes[key] = candidate, token_sha256
            members = {m.peer.key: m for m in await self.catalog.members()}
            member = members.get(key)
            leases = []
            for binding in await self.catalog.bindings():
                if binding.claude_desktop_id != snapshot.peer.actor_id:
                    continue
                sender = members.get("codex:" + binding.codex_thread_id)
                if not (
                    member
                    and member.accepts(candidate)
                    and sender
                    and sender.enabled
                    and sender.peer.project_id == binding.codex_project_id
                    and binding.enabled
                    and (
                        binding.claude_desktop_id,
                        binding.claude_native_id,
                        binding.claude_project_id,
                    )
                    == (snapshot.peer.actor_id, snapshot.peer.native_id, snapshot.peer.project_id)
                ):
                    self._leases.pop(binding.binding_id, None)
                    continue
                existing = self._leases.get(binding.binding_id)
                lease = ReceiverLease(
                    existing.lease_id
                    if existing
                    and existing.usable_for(
                        snapshot.identity,
                        self.clock.now(),
                        service_instance_id=self.instance_id,
                        binding=binding,
                    )
                    else self.ids.new(),
                    snapshot.identity,
                    self.instance_id,
                    binding.binding_id,
                    binding.revision,
                    token_sha256,
                    self.clock.now() + PEER_TTL,
                )
                self._leases[binding.binding_id] = lease
                leases.append(lease)
            return candidate, tuple(leases)

    async def join_preview(self, candidate_id: str) -> JoinPreview:
        async with self._lock:
            self._prune()
            candidate = self._candidate(candidate_id)
            current = await self._current(candidate.peer)
            candidate = replace(candidate, peer=current)
            previous = next(
                (m for m in await self.catalog.members() if m.peer.key == current.key), None
            )
            if len(self._join_previews) >= 256:
                raise HubError(E.CAPACITY_CONFIRMATION)
            value = JoinPreview(
                self.ids.new(),
                candidate,
                previous.revision if previous else 0,
                self.clock.now() + PREVIEW_TTL,
            )
            self._join_previews[value.preview_id] = value
            return value

    async def confirm_join(self, preview_id: str) -> MemberApproval:
        async with self._lock:
            self._prune()
            preview = self._join_previews.pop(preview_id, None)
            if preview is None:
                raise HubError(E.STALE_DECISION)
            current = self._candidate(preview.candidate.candidate_id)
            refreshed = await self._current(preview.candidate.peer)
            if (
                refreshed != preview.candidate.peer
                or current.receiver != preview.candidate.receiver
                or current.peer != preview.candidate.peer
            ):
                raise HubError(E.STALE_DECISION)
            previous = next(
                (m for m in await self.catalog.members() if m.peer.key == current.peer.key), None
            )
            value = MemberApproval(
                previous.member_id if previous else self.ids.new(),
                preview.previous_revision + 1,
                current.peer,
                self.ids.new(),
                self.clock.now(),
                True,
                current.receiver.runtime.versions if current.receiver else (),
            )
            # Invalidate in-memory authority even if the durable write is cancelled.
            self._leases.clear()
            await self.catalog.save_member(value, preview.previous_revision)
            return value

    async def revoke_member(self, member_id: str, revision: int) -> MemberApproval:
        async with self._lock:
            previous = next(
                (m for m in await self.catalog.members() if m.member_id == member_id), None
            )
            if previous is None or previous.revision != revision:
                raise HubError(E.STALE_DECISION)
            value = replace(
                previous,
                enabled=False,
                revision=revision + 1,
                decision_id=self.ids.new(),
                decided_at=self.clock.now(),
            )
            self._leases.clear()
            await self.catalog.save_member(value, revision)
            return value

    async def _member(self, member_id: str, endpoint: str) -> MemberApproval:
        member = next((m for m in await self.catalog.members() if m.member_id == member_id), None)
        if member is None or not member.enabled or member.peer.endpoint != endpoint:
            raise HubError(E.CALLER_NOT_BOUND)
        current = await self._current(member.peer)
        return replace(member, peer=current)

    def _receiver(self, member: MemberApproval) -> ReceiverSnapshot:
        candidate = self._candidates.get(member.peer.key)
        if candidate is None or not candidate.fresh(self.clock.now()) or candidate.receiver is None:
            raise HubError(E.RECEIVER_OFFLINE)
        if not member.accepts(candidate):
            raise HubError(E.RUNTIME_IDENTITY_CHANGED)
        return candidate.receiver

    async def binding_preview(self, codex_member_id: str, claude_member_id: str) -> BindingPreview:
        async with self._lock:
            self._prune()
            codex = await self._member(codex_member_id, "codex")
            claude = await self._member(claude_member_id, "claude")
            receiver = self._receiver(claude)
            previous = next(
                (
                    b
                    for b in await self.catalog.bindings()
                    if (b.codex_thread_id, b.claude_desktop_id)
                    == (codex.peer.actor_id, claude.peer.actor_id)
                ),
                None,
            )
            if len(self._binding_previews) >= 256:
                raise HubError(E.CAPACITY_CONFIRMATION)
            value = BindingPreview(
                self.ids.new(),
                codex,
                claude,
                receiver,
                previous.revision if previous else 0,
                self.clock.now() + PREVIEW_TTL,
            )
            self._binding_previews[value.preview_id] = value
            return value

    async def confirm_binding(self, preview_id: str) -> MessageBinding:
        async with self._lock:
            self._prune()
            preview = self._binding_previews.pop(preview_id, None)
            if preview is None:
                raise HubError(E.STALE_DECISION)
            codex = await self._member(preview.codex.member_id, "codex")
            claude = await self._member(preview.claude.member_id, "claude")
            if (
                codex != preview.codex
                or claude != preview.claude
                or self._receiver(claude) != preview.receiver
            ):
                raise HubError(E.STALE_DECISION)
            previous = next(
                (
                    b
                    for b in await self.catalog.bindings()
                    if (b.codex_thread_id, b.claude_desktop_id)
                    == (codex.peer.actor_id, claude.peer.actor_id)
                ),
                None,
            )
            value = MessageBinding(
                previous.binding_id if previous else self.ids.new(),
                preview.previous_revision + 1,
                codex.peer.actor_id,
                codex.peer.project_id,
                claude.peer.actor_id,
                claude.peer.native_id,
                claude.peer.project_id,
                self.ids.new(),
            )
            self._leases.pop(value.binding_id, None)
            await self.catalog.save_binding(value, preview.previous_revision)
            return value

    async def revoke_binding(self, binding_id: str, revision: int) -> MessageBinding:
        async with self._lock:
            previous = next(
                (b for b in await self.catalog.bindings() if b.binding_id == binding_id), None
            )
            if previous is None or previous.revision != revision:
                raise HubError(E.STALE_DECISION)
            value = replace(
                previous, enabled=False, revision=revision + 1, panel_decision_id=self.ids.new()
            )
            self._leases.pop(binding_id, None)
            await self.catalog.save_binding(value, revision)
            return value

    async def authenticate_lease(
        self,
        binding_id: str,
        lease_id: str,
        secret: bytes,
        current: ReceiverSnapshot,
        service_instance_id: str,
    ) -> ReceiverLease:
        async with self._lock:
            self._prune()
            binding = next(
                (b for b in await self.catalog.bindings() if b.binding_id == binding_id), None
            )
            lease = self._leases.get(binding_id)
            if (
                binding is None
                or lease is None
                or lease.lease_id != lease_id
                or service_instance_id != self.instance_id
                or not self.digests.matches(secret, lease.token_sha256)
                or not lease.usable_for(
                    current.identity,
                    self.clock.now(),
                    service_instance_id=self.instance_id,
                    binding=binding,
                )
            ):
                raise HubError(E.AUTHENTICATION)
            members = await self.catalog.members()
            receiver = next((m for m in members if m.peer.key == current.peer.key), None)
            observed = self._receiver(receiver) if receiver else None
            if (
                observed is None
                or observed.runtime != current.runtime
                or not observed.peer.same_identity(current.peer)
            ):
                raise HubError(E.RUNTIME_IDENTITY_CHANGED)
            await self._current(current.peer)
            return lease

    async def dispatch_context(self, caller: CodexCaller, binding_id: str) -> DispatchContext:
        lease = await self.authorize_caller(caller, binding_id)
        async with self._lock:
            self._prune()
            binding = next(
                (b for b in await self.catalog.bindings() if b.binding_id == binding_id), None
            )
            members = await self.catalog.members()
            sender = next((m for m in members if m.peer.key == "codex:" + caller.thread_id), None)
            target = next(
                (m for m in members if m.peer.key == "claude:" + lease.receiver.desktop_id), None
            )
            if (
                binding is None
                or sender is None
                or not sender.enabled
                or target is None
                or self._leases.get(binding_id) != lease
            ):
                raise HubError(E.CALLER_NOT_BOUND)
            receiver = self._receiver(target)
            current = await self._current(sender.peer)
            if not lease.usable_for(
                receiver.identity,
                self.clock.now(),
                service_instance_id=self.instance_id,
                binding=binding,
            ):
                raise HubError(E.RECEIVER_OFFLINE)
            return DispatchContext(binding, current, receiver, lease)

    async def authorize_caller(self, caller: CodexCaller, binding_id: str) -> ReceiverLease:
        async with self._lock:
            self._prune()
            binding = next(
                (b for b in await self.catalog.bindings() if b.binding_id == binding_id), None
            )
            if (
                binding is None
                or not binding.enabled
                or binding.codex_thread_id != caller.thread_id
            ):
                raise HubError(E.CALLER_NOT_BOUND)
            members = await self.catalog.members()
            sender = next((m for m in members if m.peer.key == "codex:" + caller.thread_id), None)
            target = next(
                (m for m in members if m.peer.key == "claude:" + binding.claude_desktop_id), None
            )
            if sender is None or target is None or not sender.enabled or not target.enabled:
                raise HubError(E.CALLER_NOT_BOUND)
            current = await self._current(sender.peer)
            await self._current(target.peer)
            receiver = self._receiver(target)
            authorize_binding(binding, caller, current.project_id, receiver.identity)
            lease = self._leases.get(binding_id)
            if lease is None or not lease.usable_for(
                receiver.identity,
                self.clock.now(),
                service_instance_id=self.instance_id,
                binding=binding,
            ):
                raise HubError(E.RECEIVER_OFFLINE)
            return lease

    async def snapshot(
        self,
    ) -> tuple[tuple[JoinCandidate, ...], tuple[MemberApproval, ...], tuple[MessageBinding, ...]]:
        async with self._lock:
            self._prune()
            return (
                tuple(self._candidates.values()),
                await self.catalog.members(),
                await self.catalog.bindings(),
            )

    async def close(self) -> None:
        async with self._lock:
            self._leases.clear()
            self._hashes.clear()
            self._candidates.clear()
            self._join_previews.clear()
            self._binding_previews.clear()
