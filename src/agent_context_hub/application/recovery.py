"""Explicit Claude log adoption with provenance mapping and new target coverage."""

from dataclasses import replace

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.inventory import inventory_scope
from agent_context_hub.domain.models import ByteRange
from agent_context_hub.domain.recovery import NativeRecovery, OriginAlias
from agent_context_hub.domain.sync import (
    Pair,
    SourceView,
    SyncDecision,
    bind,
    blockers_after,
    check_extension,
)

from .native_identity import NativeIdentityService
from .recovery_ports import InheritanceCodec, RecoveryCatalog
from .sync import SyncService


class RecoveryService:
    def __init__(
        self,
        sync: SyncService,
        native: NativeIdentityService,
        catalog: RecoveryCatalog,
        inheritance: InheritanceCodec,
    ) -> None:
        self.sync, self.native, self.catalog, self.inheritance = sync, native, catalog, inheritance

    async def propose(self, pair_id: str) -> NativeRecovery:
        async with self.sync._lock:
            pair = await self.sync.catalog.pair(pair_id)
            if pair.state != "active" or pair.claude_desktop_id is None:
                raise HubError(ErrorCode.RUNTIME_IDENTITY_REQUIRED)
            side = "left" if pair.left.identity.endpoint == "claude" else "right"
            old = pair.member(side)
            project = pair.left_project if side == "left" else pair.right_project
            observation = await self.native.catalog.latest("claude", pair.claude_desktop_id)
            if observation is None:
                raise HubError(ErrorCode.RUNTIME_IDENTITY_REQUIRED)
            self.native._fresh(observation)
            current = await self.native.clients.claude_desktop(pair.claude_desktop_id)
            if (
                current.project.kind == "unknown"
                or current.project != project
                or old.workspace_key is None
                or current.project.workspace_key != old.workspace_key
                or inventory_scope(current.project)
                != self.native.scope(observation.scope_id).project
            ):
                raise HubError(ErrorCode.PROJECT_CHANGED)
            if observation.native_id != current.identity.session_id:
                raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED)
            if current.identity == old.identity and observation.source_key == old.source_key:
                raise HubError(ErrorCode.INVALID_INPUT)
            snapshot = await self.sync.archives.archive_selected(observation.transcript_path)
            if snapshot.source.identity != current.identity:
                raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED)
            fresh = await self.sync.view(snapshot.snapshot_id)
            original = await self.sync.archives.manifest(old.snapshot)
            old_capture = await self.sync.archives.archive_selected(original.source.source_locator)
            old_view = await self.sync.view(old_capture.snapshot_id, bound=None, pair_id=pair_id)
            check_extension(old, replace(old_view, client_project=project or current.project))
            if blockers_after(old_view, old.boundary):
                raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
            old_manifest, _, old_records = await self.sync.archives.evidence(
                old_capture.snapshot_id
            )
            new_manifest, _, new_records = await self.sync.archives.evidence(fresh.snapshot)
            end = old_manifest.evidence.complete_end
            total = sum(ref.size for ref in new_manifest.objects)
            spans = (
                (ByteRange(0, end),)
                if total == end
                else (ByteRange(0, end), ByteRange(end, total))
                if 0 < end < total
                else ()
            )
            old_ids = old_manifest.source.session_ids or (old_manifest.source.identity.session_id,)
            new_ids = new_manifest.source.session_ids or (new_manifest.source.identity.session_id,)
            inherited_prefix = (
                0 < end <= new_manifest.evidence.complete_end
                and new_ids[: len(old_ids)] == old_ids
                and (await self.sync.objects.digest_ranges(new_manifest.objects, spans))[0]
                == old_manifest.evidence.complete_sha256
            )
            # Only already excluded, byte-identical inherited prefix gaps may cross generations.
            unsafe = [
                gap
                for gap in fresh.blocking_issues
                if not (
                    inherited_prefix
                    and gap.start is not None
                    and gap.start < old.boundary
                    and any(
                        previous.code == gap.code
                        and previous.start == gap.start
                        and previous.end == gap.end
                        for previous in old_view.blocking_issues
                    )
                )
            ]
            if unsafe or (fresh.blockers and not fresh.blocking_issues):
                raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
            differences = self.inheritance.differences(
                old_manifest, old_records, new_manifest, new_records
            )
            aliases = (
                ()
                if differences
                else self.inheritance.aliases(
                    old_manifest,
                    tuple(r for r, _ in old_records),
                    new_manifest,
                    tuple(r for r, _ in new_records),
                    prefix_inherited=inherited_prefix,
                )
            )
            previous = {
                a.origin: a.canonical
                for a in await self.catalog.aliases(pair_id, old.source_key, old.generation)
            }
            aliases = tuple(
                OriginAlias(a.origin, previous.get(a.canonical, a.canonical)) for a in aliases
            )
            copies = await self.sync._copies(pair_id)
            other_side = "right" if side == "left" else "left"
            old_other = pair.member(other_side)
            other_view = await self.sync._refresh(old_other, copies, pair_id)
            other_project = pair.right_project if side == "left" else pair.left_project
            if other_view.client_project != other_project:
                raise HubError(ErrorCode.PROJECT_CHANGED)
            other_new = tuple(
                i
                for i in other_view.items
                if i.origin not in old_other.seen
                and i.origin not in copies
                and i.source_span.end > old_other.boundary
            )
            inherited = {a.origin for a in aliases}
            own_new = [
                i for i in fresh.items if i.origin not in inherited and i.origin not in copies
            ]
            old_new = [
                i
                for i in old_view.items
                if i.origin not in old.seen
                and i.origin not in copies
                and i.source_span.end > old.boundary
            ]
            other_member = replace(
                old_other,
                snapshot=other_view.snapshot,
                branch=other_view.branch,
                anchors=other_view.anchors,
                seen=tuple(i.origin for i in other_view.items),
                known=tuple(dict.fromkeys((*old_other.known, *(i.origin for i in other_new)))),
            )
            pending = tuple(
                d.delivery_id
                for d in await self.sync.catalog.deliveries(pair_id)
                if d.side == side and d.status not in ("confirmed", "superseded")
            )
            now = self.sync.hub.clock.now()
            history = tuple(
                item
                for item in pair.timeline
                if item.origin in (*old.known, *old.carried_known) and item.origin not in old.seen
            )
            history_bytes = 0
            if history:
                body, _ = self.sync.codec.body(
                    tuple(
                        [(i.origin, i.kind, await self.sync.objects.read(i.body)) for i in history]
                    )
                )
                history_bytes = len(body)
            plan = NativeRecovery(
                self.sync.ids.new(),
                pair_id,
                pair.revision,
                side,
                old,
                bind(fresh),
                current.project,
                observation.observation_id,
                aliases,
                pending,
                now,
                min(now + 300, observation.observed_at + 300),
                old_snapshot=old_capture.snapshot_id,
                other=other_member,
                order_required=bool(other_new and (own_new or old_new)),
                eligible_history=tuple(i.origin for i in history),
                eligible_history_bytes=history_bytes,
                differences=differences,
            )
            for existing in await self.catalog.plans(pair_id):
                if (
                    existing.state == "proposed"
                    and existing.format_version == 3
                    and existing.pair_revision == pair.revision
                    and existing.proposed.snapshot == fresh.snapshot
                    and existing.old_snapshot == old_capture.snapshot_id
                    and existing.observation_id == observation.observation_id
                    and existing.other == other_member
                    and existing.pending_deliveries == pending
                    and now < existing.expires_at
                ):
                    return existing
            await self.catalog.save(plan, None)
            return plan

    async def _validate(self, plan: NativeRecovery, pair: Pair) -> SourceView:
        if pair.revision != plan.pair_revision or pair.member(plan.side) != plan.old:
            raise HubError(ErrorCode.STALE_DECISION)
        if not plan.created_at <= self.sync.hub.clock.now() < plan.expires_at:
            raise HubError(ErrorCode.STALE_DECISION)
        observation = await self.native.catalog.observation(plan.observation_id)
        self.native._fresh(observation)
        current = await self.native.clients.claude_desktop(pair.claude_desktop_id or "")
        if current.identity != plan.proposed.identity or current.project != plan.project:
            raise HubError(ErrorCode.RUNTIME_IDENTITY_CHANGED)
        if inventory_scope(current.project) != self.native.scope(observation.scope_id).project:
            raise HubError(ErrorCode.PROJECT_CHANGED)
        selected = await self.sync.archives.archive_selected(observation.transcript_path)
        # No quietly expanded scope after the user saw a migration preview.
        if selected.snapshot_id != plan.proposed.snapshot:
            raise HubError(ErrorCode.STALE_DECISION)
        original = await self.sync.archives.manifest(plan.old_snapshot or plan.old.snapshot)
        old_current = await self.sync.archives.archive_selected(original.source.source_locator)
        if old_current.snapshot_id != original.snapshot_id:
            raise HubError(ErrorCode.STALE_DECISION)
        fresh = await self.sync.view(plan.proposed.snapshot, plan.proposed.branch)
        other = pair.member("right" if plan.side == "left" else "left")
        other_view = await self.sync._refresh(
            other, await self.sync._copies(pair.pair_id), pair.pair_id
        )
        if plan.other is None or other_view.snapshot != plan.other.snapshot:
            raise HubError(ErrorCode.STALE_DECISION)
        expected_other = pair.right_project if plan.side == "left" else pair.left_project
        if other_view.client_project != expected_other:
            raise HubError(ErrorCode.PROJECT_CHANGED)
        if (
            current.title is None
            or fresh.title is None
            or current.title.strip() != fresh.title.strip()
        ):
            raise HubError(ErrorCode.TARGET_CHANGED)
        if (
            not fresh.title
            or not other_view.title
            or fresh.title.strip() != other_view.title.strip()
        ):
            raise HubError(ErrorCode.TARGET_CHANGED)
        return fresh

    async def decide(
        self,
        recovery_id: str,
        revision: int,
        choice: str,
        *,
        acknowledge_unresolved: bool = False,
        order: str | None = None,
        history_choice: str | None = None,
    ) -> NativeRecovery:
        async with self.sync._lock:
            plan = await self.catalog.get(recovery_id)
            if plan.state != "proposed":
                if (
                    plan.decided_revision == revision
                    and plan.choice == choice
                    and plan.selected_order == order
                    and (
                        plan.history_choice == history_choice
                        or not plan.eligible_history
                        and plan.history_choice == "replay"
                        and history_choice is None
                        and choice == "adopt_log"
                    )
                ):
                    return plan
                raise HubError(ErrorCode.STALE_DECISION)
            if revision != plan.revision or choice not in ("adopt_log", "cancel"):
                raise HubError(ErrorCode.STALE_DECISION)
            pair = await self.sync.catalog.pair(plan.pair_id)
            if choice == "cancel":
                cancelled = replace(
                    plan,
                    state="cancelled",
                    choice=choice,
                    decided_revision=revision,
                    revision=revision + 1,
                )
                await self.catalog.save(cancelled, plan.revision)
                return cancelled
            if plan.format_version != 3:
                raise HubError(ErrorCode.STALE_DECISION)
            if plan.differences:
                raise HubError(ErrorCode.INHERITANCE_UNRESOLVED)
            if history_choice not in (None, "replay", "carry_confirmed"):
                raise HubError(ErrorCode.INVALID_INPUT)
            if plan.eligible_history and history_choice is None:
                raise HubError(ErrorCode.HISTORY_CONFIRMATION)
            history_choice = history_choice or "replay"
            if plan.pending_deliveries and not acknowledge_unresolved:
                raise HubError(ErrorCode.DELIVERY_UNKNOWN)
            if (
                order not in (None, "left_first", "right_first")
                or plan.order_required
                and order is None
            ):
                raise HubError(ErrorCode.DIVERGED)

            async def write() -> NativeRecovery:
                fresh = await self._validate(plan, pair)
                aliases = {a.origin: a.canonical for a in plan.aliases}
                inherited = frozenset(aliases.values())
                copies = await self.sync._copies(pair.pair_id)
                items = tuple(
                    replace(item, origin=aliases.get(item.origin, item.origin))
                    for item in fresh.items
                    if aliases.get(item.origin, item.origin) not in copies
                )
                old_view = await self.sync.view(
                    plan.old_snapshot or plan.old.snapshot, pair_id=pair.pair_id
                )
                old_additions = tuple(
                    i
                    for i in old_view.items
                    if i.origin not in plan.old.seen
                    and i.origin not in copies
                    and i.source_span.end > plan.old.boundary
                )
                old_origins = (
                    set(plan.old.seen)
                    | {item.origin for item in pair.timeline}
                    | inherited
                    | {item.origin for item in old_additions}
                )
                additions = (
                    *old_additions,
                    *(item for item in items if item.origin not in old_origins),
                )
                other_side = "right" if plan.side == "left" else "left"
                assert plan.other is not None
                other_view = await self.sync.view(
                    plan.other.snapshot, plan.other.branch, pair_id=pair.pair_id, copies=copies
                )
                before_other = pair.member(other_side)
                other_additions = tuple(
                    i
                    for i in other_view.items
                    if i.origin not in before_other.seen
                    and i.origin not in copies
                    and i.source_span.end > before_other.boundary
                )
                by_side = {plan.side: additions, other_side: other_additions}
                ordered_sides = ("right", "left") if order == "right_first" else ("left", "right")
                tail = tuple(
                    item for selected_side in ordered_sides for item in by_side[selected_side]
                )
                member = replace(
                    bind(fresh),
                    baseline_end=plan.old.baseline_end,
                    active_boundary=fresh.complete_end,
                    seen=tuple(item.origin for item in items),
                    known=tuple(item.origin for item in items),
                    carried_known=plan.eligible_history
                    if history_choice == "carry_confirmed"
                    else (),
                    carried_from=plan.recovery_id if history_choice == "carry_confirmed" else None,
                )
                updated = replace(
                    pair,
                    revision=pair.revision + 1,
                    issue=None,
                    format_version=7,
                    timeline=(*pair.timeline, *tail),
                    left=member if plan.side == "left" else plan.other,
                    right=member if plan.side == "right" else plan.other,
                )
                pending = tuple(
                    d
                    for d in await self.sync.catalog.deliveries(pair.pair_id)
                    if d.side == plan.side and d.status not in ("confirmed", "superseded")
                )
                if tuple(d.delivery_id for d in pending) != plan.pending_deliveries:
                    raise HubError(ErrorCode.STALE_DECISION)
                retired = tuple(
                    replace(
                        d,
                        status="superseded",
                        superseded_by=plan.recovery_id,
                        revision=d.revision + 1,
                        format_version=max(3, d.format_version),
                    )
                    for d in pending
                )
                accepted = replace(
                    plan,
                    state="accepted",
                    choice=choice,
                    revision=plan.revision + 1,
                    decided_revision=revision,
                    selected_order=order,
                    history_choice=history_choice,
                )
                await self.catalog.apply(
                    accepted,
                    plan.revision,
                    updated,
                    pair.revision,
                    retired,
                    SyncDecision(
                        plan.recovery_id,
                        "native_log_migration",
                        revision,
                        choice,
                        self.sync.hub.clock.now(),
                    ),
                )
                self.sync.hub._log(
                    "native_log_adopted", pair_id=pair.pair_id, recovery_id=plan.recovery_id
                )
                return accepted

            return await self.sync.hub.change((pair.left.lock_key, pair.right.lock_key), write)
