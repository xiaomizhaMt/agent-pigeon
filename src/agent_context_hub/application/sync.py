"""Explicit pairing, immutable delivery, native evidence reconciliation and recovery."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import asdict, replace

from agent_context_hub.domain.archive import RecordInfo, SnapshotManifest
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.legacy import same_sources
from agent_context_hub.domain.projects import ClientProject, matching_projects
from agent_context_hub.domain.runtime_identity import RuntimeAuthorization
from agent_context_hub.domain.sync import (
    BoundSource,
    BranchOrder,
    Chunk,
    Delivery,
    Exclusion,
    Pair,
    ProjectScope,
    SourceView,
    SuccessorIssue,
    SyncDecision,
    apply_receipts,
    assess_capacity,
    bind,
    check_extension,
    check_titles,
    confirm_pair,
    credit_pair,
    extend_pair,
    missing_items,
    stable_scope,
)

from .archives import ArchiveService
from .controls import ControlService
from .ports import ArchivePort, Identifiers
from .project_ports import ClientProjects
from .read_copies import ReadCopyService
from .recovery_ports import RecoveryCatalog
from .runtime_identity import RuntimeIdentityService
from .service import HubService
from .sync_ports import CapacityPort, DeliveryFiles, ReceiptReader, SyncCatalog, SyncCodec

type EvidenceCache = dict[str, tuple[SnapshotManifest, tuple[tuple[RecordInfo, bytes], ...]]]


class SyncService:
    def __init__(
        self,
        hub: HubService,
        archives: ArchiveService,
        catalog: SyncCatalog,
        codec: SyncCodec,
        receipts: ReceiptReader,
        objects: ArchivePort,
        files: DeliveryFiles,
        ids: Identifiers,
        identity: RuntimeIdentityService,
        projects: ClientProjects,
        capacity: CapacityPort | None = None,
        controls: ControlService | None = None,
        recoveries: RecoveryCatalog | None = None,
        read_copies: ReadCopyService | None = None,
    ) -> None:
        self.hub = hub
        self.archives = archives
        self.catalog = catalog
        self.codec = codec
        self.receipt_reader = receipts
        self.objects = objects
        self.files = files
        self.ids = ids
        self.identity = identity
        self.projects = projects
        self.capacity = capacity
        self.controls = controls
        self.recoveries = recoveries
        self.read_copies = read_copies
        self._lock = asyncio.Lock()
        self.binding_check: Callable[[Pair], Awaitable[None]] | None = None

    async def _authorize(
        self, pair: Pair, purpose: str, side: str | None = None
    ) -> RuntimeAuthorization:
        if self.identity.native is not None:
            try:
                proof = await self.identity.native.authorize(pair, purpose, side)
                if proof is not None:
                    return proof
            except HubError as exc:
                if exc.code != ErrorCode.RUNTIME_IDENTITY_REQUIRED:
                    raise
                # A user-requested, freshly verified P3 collection remains available.
                # Changes/conflicts above must never fall back around the pause.
        return await self.identity.authorize(pair, purpose)

    def _log(self, event: str, pair: Pair, delivery: Delivery | None = None) -> None:
        fields: dict[str, str | int] = {
            "pair_id": pair.pair_id,
            "left_source": pair.left.source_key,
            "right_source": pair.right.source_key,
        }
        if delivery is not None:
            fields.update(
                delivery_id=delivery.delivery_id,
                target_id=delivery.target.session_id,
                status=delivery.status,
                confirmed_bytes=delivery.confirmed_through,
            )
        self.hub._log(event, **fields)

    async def view(
        self,
        snapshot: str,
        branch: str | None = None,
        bound: BoundSource | None = None,
        copies: frozenset[str] = frozenset(),
        pair_id: str | None = None,
        pair_context: Pair | None = None,
        preview: bool = False,
    ) -> SourceView:
        manifest, projection, records = await self.archives.evidence(snapshot)
        if bound:
            old = {a.ordinal: a.sha256 for a in bound.anchors}
            current = {r.ordinal: r.sha256 for r in projection.records}
            eligible = [
                b
                for b in projection.branches
                if b.status not in ("sidechain", "ambiguous")
                and all(i in b.records and current.get(i) == digest for i, digest in old.items())
            ]
            if len(eligible) != 1:
                raise HubError(ErrorCode.TARGET_CHANGED)
            previous = await self.archives.manifest(bound.snapshot)
            chosen = set(eligible[0].records)
            if any(
                not record.sidechain
                and record.ordinal not in chosen
                and record.position.start >= previous.evidence.complete_end
                and record.position.end <= manifest.evidence.complete_end
                for record in projection.records
            ):
                # An old selected leaf still existing does not prove the new main branch is active.
                raise HubError(ErrorCode.TARGET_CHANGED)
            branch = eligible[0].branch_id
        elif branch is None:
            eligible = [
                b for b in projection.branches if b.status not in ("sidechain", "ambiguous")
            ]
            if len(eligible) != 1:
                raise HubError(ErrorCode.AMBIGUOUS_BRANCH)
            branch = eligible[0].branch_id
        if branch == "all" or not any(
            b.branch_id == branch and b.status not in ("ambiguous", "sidechain")
            for b in projection.branches
        ):
            raise HubError(ErrorCode.AMBIGUOUS_BRANCH)
        controls = await self.identity.controls(manifest, records)
        aliases = (
            {
                a.origin: a.canonical
                for a in await self.recoveries.aliases(
                    pair_id, manifest.source_key, manifest.source_generation
                )
            }
            if self.recoveries is not None and pair_id is not None
            else {}
        )
        copies = copies | frozenset(
            raw for raw, canonical in aliases.items() if canonical in copies
        )
        bridge_controls = (
            await self.controls.origins(manifest, records)
            if self.controls is not None
            else frozenset()
        )
        read_copies: frozenset[str] = frozenset()
        unverified: frozenset[str] = frozenset()
        legacy_issues: frozenset[str] = frozenset()
        context = pair_context or (await self.catalog.pair(pair_id) if pair_id else None)
        if self.read_copies is not None and context is not None:
            selected = set(next(b for b in projection.branches if b.branch_id == branch).records)
            selected_records = tuple((r, raw) for r, raw in records if r.ordinal in selected)
            read_copies, unverified = await self.read_copies.recognize(
                context,
                manifest,
                selected_records,
                persist=not (preview or context.state == "proposed" and bool(context.predecessors)),
            )
            read_copies |= await self.read_copies.catalog.origins(context.pair_id)
            read_copies |= frozenset(
                raw for raw, canonical in aliases.items() if canonical in read_copies
            )
            copies |= read_copies
            unverified -= read_copies
            legacy_issues = await self.read_copies.successor_issues(
                context, manifest, selected_records, read_copies | copies
            )
        value, bodies = self.codec.render(
            manifest, projection, records, branch, copies, controls, bridge_controls, read_copies
        )
        if context is not None:
            origins = {item.origin for item in value.items}
            for historical in await self.catalog.pairs():
                if historical.state == "retired" and any(
                    a.identity == b.identity or a.source_key == b.source_key
                    for a in (historical.left, historical.right)
                    for b in (context.left, context.right)
                ):
                    legacy_issues |= origins & await self._direct_copies(historical.pair_id)
        value = replace(
            value,
            legacy_copy_issues=tuple(sorted(legacy_issues)),
            warnings=("unverified_read_copy_retained",) if unverified else (),
            items=tuple(
                replace(item, origin=aliases.get(item.origin, item.origin)) for item in value.items
            ),
        )
        for item, body in zip(value.items, bodies, strict=True):
            if await self.objects.put(body) != item.body:
                raise HubError(ErrorCode.STORAGE_CORRUPT)
        value = replace(
            value,
            client_project=await self.projects.observe(value.identity, value.project, value.title),
        )
        if bound:
            check_extension(bound, value)
            if any(
                issue.code in ("rollback_view_unresolved", "branch_structure_unresolved")
                and (issue.start is None or issue.start >= bound.boundary)
                for issue in value.blocking_issues
            ):
                raise HubError(ErrorCode.TARGET_CHANGED)
        return value

    async def _refresh(
        self, member: BoundSource, copies: frozenset[str], pair_id: str | None = None
    ) -> SourceView:
        original = await self.archives.manifest(member.snapshot)
        source = await self.archives.sources.probe(original.source.source_locator)
        if (
            self.archives.sources.source_key(source) != member.source_key
            or source.identity != member.identity
        ):
            raise HubError(ErrorCode.TARGET_CHANGED)
        current = await self.archives.archive_selected(source.source_locator)
        return await self.view(current.snapshot_id, bound=member, copies=copies, pair_id=pair_id)

    async def project_sources(self) -> tuple[SourceView, ...]:
        views = []
        for selected in await self.archives.selected():
            if selected.latest:
                try:
                    views.append(await self.view(selected.latest))
                except HubError:
                    continue  # selected/archives exposes the actual ambiguity/error separately
        return tuple(views)

    async def candidates(
        self, views: tuple[SourceView, ...] | None = None
    ) -> tuple[tuple[SourceView, SourceView], ...]:
        pairs = await self.catalog.pairs()
        already_considered = {
            frozenset((p.left.source_key, p.right.source_key))
            for p in pairs
            if p.state != "retired"
        }
        rejected = {
            frozenset((p.left.source_key, p.right.source_key))
            for p in pairs
            if p.state == "rejected"
        }
        views = views if views is not None else await self.project_sources()
        matches = tuple(
            (a, b)
            for a in views
            for b in views
            if a.identity.endpoint == "codex"
            and b.identity.endpoint == "claude"
            and a.title
            and b.title
            and a.title.strip() == b.title.strip()
            and matching_projects(a.client_project, b.client_project)
            and frozenset((a.source_key, b.source_key)) not in rejected
        )
        # No arbitrary choice when more than one selected source satisfies the same scope/title.
        return tuple(
            (a, b)
            for a, b in matches
            if frozenset((a.source_key, b.source_key)) not in already_considered
            and sum(x.source_key == a.source_key for x, _ in matches) == 1
            and sum(y.source_key == b.source_key for _, y in matches) == 1
        )

    @staticmethod
    def _scope(left: ClientProject | None, right: ClientProject | None) -> ProjectScope:
        if left is None or right is None or "unknown" in (left.kind, right.kind):
            raise HubError(ErrorCode.PROJECT_UNKNOWN)
        if not matching_projects(left, right):
            raise HubError(ErrorCode.PROJECT_MISMATCH)
        return (
            ProjectScope("projectless")
            if left.kind == "projectless"
            else ProjectScope("project", left.name, left.directory, right.directory)
        )

    async def _unique_scope(self, left: SourceView, right: SourceView) -> None:
        rejected = {
            frozenset((p.left.source_key, p.right.source_key))
            for p in await self.catalog.pairs()
            if p.state == "rejected"
        }
        for selected in await self.archives.selected():
            if selected.latest is None or selected.source_key in (
                left.source_key,
                right.source_key,
            ):
                continue
            manifest = await self.archives.manifest(selected.latest)
            source = manifest.source
            if source.title is None or source.title.strip() != (left.title or "").strip():
                continue
            own = left if source.identity.endpoint == left.identity.endpoint else right
            if source.identity.endpoint != own.identity.endpoint:
                continue
            peer = right if own is left else left
            if frozenset((selected.source_key, peer.source_key)) in rejected:
                continue
            membership = await self.projects.observe(source.identity, source.project, source.title)
            if matching_projects(own.client_project, membership):
                raise HubError(ErrorCode.PROJECT_AMBIGUOUS)

    async def _check_projects(self, pair: Pair, left: SourceView, right: SourceView) -> None:
        self._scope(left.client_project, right.client_project)
        if (
            pair.left_project != left.client_project
            or pair.right_project != right.client_project
            or pair.project_scope != self._scope(left.client_project, right.client_project)
        ):
            raise HubError(ErrorCode.PROJECT_CHANGED)

    async def refresh_projects(self, pair_id: str) -> Pair:
        pair = await self.catalog.pair(pair_id)
        if pair.state != "proposed":
            raise HubError(ErrorCode.STALE_DECISION)
        return await self.propose(
            pair.left.snapshot, pair.right.snapshot, pair.left.branch, pair.right.branch
        )

    async def propose(
        self,
        left_snapshot: str,
        right_snapshot: str,
        left_branch: str | None = None,
        right_branch: str | None = None,
    ) -> Pair:
        async with self._lock:
            left = await self.view(left_snapshot, left_branch)
            right = await self.view(right_snapshot, right_branch)
            check_titles(left, right)
            scope = None
            if matching_projects(left.client_project, right.client_project):
                await self._unique_scope(left, right)
                scope = self._scope(left.client_project, right.client_project)
            pair = Pair(
                self.ids.new(),
                stable_scope(left.client_project) or left.project,
                (left.title or "").strip(),
                bind(left),
                bind(right),
                project_scope=scope,
                scope_evidence="automatic_client_metadata/1",
                format_version=5,
                left_project=left.client_project,
                right_project=right.client_project,
            )
            predecessors = tuple(
                p.pair_id
                for p in await self.catalog.pairs()
                if p.state == "retired" and same_sources(p, pair)
            )
            provisional = replace(
                pair,
                predecessors=predecessors,
                format_version=8 if predecessors else pair.format_version,
            )
            copies: frozenset[str] = frozenset()
            for identifier in predecessors:
                copies |= await self._direct_copies(identifier)
            related = any(
                p.state == "retired"
                and any(
                    a.identity == b.identity or a.source_key == b.source_key
                    for a in (p.left, p.right)
                    for b in (pair.left, pair.right)
                )
                for p in await self.catalog.pairs()
            )
            if related:
                left = await self.view(
                    left.snapshot,
                    left.branch,
                    copies=copies,
                    pair_context=provisional,
                    preview=True,
                )
                right = await self.view(
                    right.snapshot,
                    right.branch,
                    copies=copies,
                    pair_context=provisional,
                    preview=True,
                )
            issues = tuple(
                SuccessorIssue(v.identity.endpoint, v.source_key, v.snapshot, origin)
                for v in (left, right)
                for origin in v.legacy_copy_issues
            )
            pair = replace(
                provisional,
                left=bind(left),
                right=bind(right),
                successor_issues=issues,
                format_version=8 if predecessors or issues else provisional.format_version,
            )
            expected = None
            for old in await self.catalog.pairs():
                if old.state == "retired":
                    continue
                if (old.left.source_key, old.right.source_key) == (
                    left.source_key,
                    right.source_key,
                ):
                    if old.state != "proposed" or (
                        (old.left.snapshot, old.right.snapshot) == (left.snapshot, right.snapshot)
                        and (old.left_project, old.right_project)
                        == (left.client_project, right.client_project)
                    ):
                        return old
                    pair = replace(pair, pair_id=old.pair_id, revision=old.revision + 1)
                    expected = old.revision
                    break

            async def write() -> Pair:
                await self.catalog.save(pair, expected)
                self._log("pair_proposed", pair)
                return pair

            return await self.hub.change((pair.left.lock_key, pair.right.lock_key), write)

    async def decide_pair(
        self,
        pair_id: str,
        revision: int,
        choice: str,
        project_scope: ProjectScope | None = None,
        *,
        directory_difference_acknowledged: bool = False,
    ) -> Pair:
        async with self._lock:
            pair = await self.catalog.pair(pair_id)
            if choice != "reject" and pair.successor_issues:
                raise HubError(ErrorCode.LEGACY_COPY_UNRESOLVED)
            if (
                self.binding_check is not None
                and pair.state == "proposed"
                and pair.revision == revision
                and choice in ("full_to_left", "full_to_right", "from_boundaries")
            ):
                # This read also publishes a conservative inventory index. Keep it
                # under the sync lock but outside hub.change's publication lock.
                await self.binding_check(pair)

            async def write() -> Pair:
                if pair.state != "proposed":
                    if pair.state == "retired":
                        raise HubError(ErrorCode.LEGACY_PAIR_RETIRED)
                    if (
                        pair.decided_revision == revision
                        and pair.decision == choice
                        and (project_scope is None or pair.project_scope == project_scope)
                    ):
                        return pair
                    raise HubError(ErrorCode.STALE_DECISION)
                if choice == "reject":
                    if pair.revision != revision:
                        raise HubError(ErrorCode.STALE_DECISION)
                    rejected = replace(
                        pair,
                        state="rejected",
                        revision=revision + 1,
                        decision=choice,
                        decided_revision=revision,
                    )
                    await self.catalog.save(
                        rejected,
                        pair.revision,
                        decision=SyncDecision(
                            pair_id, "pairing", revision, choice, self.hub.clock.now()
                        ),
                    )
                    self._log("pair_rejected", rejected)
                    return rejected
                scope = self._scope(pair.left_project, pair.right_project)
                if project_scope is not None and project_scope != scope:
                    raise HubError(ErrorCode.INVALID_INPUT)
                if (
                    scope.kind == "project"
                    and scope.left_directory != scope.right_directory
                    and not directory_difference_acknowledged
                ):
                    raise HubError(ErrorCode.PROJECT_DIRECTORY_CONFIRMATION)
                if pair.revision != revision or choice not in (
                    "full_to_left",
                    "full_to_right",
                    "from_boundaries",
                ):
                    raise HubError(ErrorCode.STALE_DECISION)
                authorization = await self._authorize(pair, "bind")
                copies = await self._copies(pair.pair_id)
                left = await self._refresh(pair.left, copies, pair.pair_id)
                right = await self._refresh(pair.right, copies, pair.pair_id)
                if left.legacy_copy_issues or right.legacy_copy_issues:
                    raise HubError(ErrorCode.LEGACY_COPY_UNRESOLVED)
                await self._check_projects(pair, left, right)
                await self._unique_scope(left, right)
                claude = left if left.identity.endpoint == "claude" else right
                if claude.client_project.desktop_id != authorization.desktop_id:
                    raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED)
                # Refresh validates an unchanged identity/generation and an append-only branch.
                # Approve the displayed cutoffs; later work must remain an ordinary delta.
                check_titles(left, right)
                if left.title is None or left.title.strip() != pair.title:
                    raise HubError(ErrorCode.STALE_DECISION)
                left = await self.view(
                    pair.left.snapshot,
                    pair.left.branch,
                    copies=copies,
                    pair_context=pair,
                    preview=True,
                )
                right = await self.view(
                    pair.right.snapshot,
                    pair.right.branch,
                    copies=copies,
                    pair_context=pair,
                    preview=True,
                )
                await self._check_projects(pair, left, right)
                updated = confirm_pair(pair, choice, revision, left, right, scope)
                updated = replace(
                    updated,
                    claude_desktop_id=authorization.desktop_id,
                    format_version=max(5, pair.format_version),
                    scope_evidence="automatic_client_metadata/1",
                )
                await self.catalog.save(
                    updated,
                    pair.revision,
                    decision=SyncDecision(
                        pair.pair_id,
                        "pairing",
                        revision,
                        choice,
                        self.hub.clock.now(),
                        project_scope=scope,
                    ),
                )
                self._log("pair_decided", updated)
                return updated

            return await self.hub.change((pair.left.lock_key, pair.right.lock_key), write)

    async def _copies(self, pair_id: str) -> frozenset[str]:
        result = await self._direct_copies(pair_id)
        if self.read_copies is not None:
            for old in await self.read_copies.predecessors(await self.catalog.pair(pair_id)):
                result |= await self._direct_copies(old.pair_id)
        return result

    async def _direct_copies(self, pair_id: str) -> frozenset[str]:
        receipts = frozenset(
            key
            for r in await self.catalog.receipts(pair_id)
            for key in (*r.call_origins, *r.result_origins)
        )
        return receipts | (
            await self.read_copies.catalog.origins(pair_id)
            if self.read_copies is not None
            else frozenset()
        )

    async def inspect_order(self, pair_id: str) -> tuple[Pair, SourceView, SourceView]:
        """Archive a preview only; no ordering decision, coverage credit or delivery."""
        async with self._lock:
            pair = await self.catalog.pair(pair_id)
            if pair.state != "active":
                raise HubError(ErrorCode.PAIRING_REQUIRED)
            if any(
                d.status not in ("confirmed", "superseded")
                for d in await self.catalog.deliveries(pair_id)
            ):
                raise HubError(ErrorCode.DELIVERY_UNKNOWN)
            copies = await self._copies(pair_id)
            left = await self._refresh(pair.left, copies, pair.pair_id)
            right = await self._refresh(pair.right, copies, pair.pair_id)
            await self._check_projects(pair, left, right)
            # Full validation without persisting the proposed order.
            extend_pair(pair, left, right, copies, order="left_first")
            return pair, left, right

    async def decide_order(self, pair_id: str, value: BranchOrder) -> Pair:
        async with self._lock:
            pair = await self.catalog.pair(pair_id)
            if pair.last_order == value:
                return pair
            if pair.revision != value.displayed_revision or value.choice not in (
                "left_first",
                "right_first",
            ):
                raise HubError(ErrorCode.STALE_DECISION)

            async def write() -> Pair:
                if any(
                    d.status not in ("confirmed", "superseded")
                    for d in await self.catalog.deliveries(pair_id)
                ):
                    raise HubError(ErrorCode.DELIVERY_UNKNOWN)
                await self._authorize(pair, "prepare")
                copies = await self._copies(pair_id)
                left = await self._refresh(pair.left, copies, pair.pair_id)
                right = await self._refresh(pair.right, copies, pair.pair_id)
                if (left.snapshot, right.snapshot) != (value.left_snapshot, value.right_snapshot):
                    raise HubError(ErrorCode.STALE_DECISION)
                await self._check_projects(pair, left, right)
                updated = replace(
                    extend_pair(pair, left, right, copies, order=value.choice),
                    last_order=value,
                    format_version=max(pair.format_version, 5),
                )
                await self.catalog.save(
                    updated,
                    pair.revision,
                    decision=SyncDecision(
                        pair_id,
                        "independent_branch_order",
                        value.displayed_revision,
                        value.choice + ":" + value.left_snapshot + ":" + value.right_snapshot,
                        self.hub.clock.now(),
                    ),
                )
                self._log("branch_order_decided", updated)
                return updated

            return await self.hub.change((pair.left.lock_key, pair.right.lock_key), write)

    async def _eligible_target(self, pair: Pair, delivery: Delivery, purpose: str) -> SourceView:
        if pair.state == "retired" or delivery.status == "cancelled":
            raise HubError(ErrorCode.LEGACY_PAIR_RETIRED)
        member = pair.member(delivery.side)
        if (
            delivery.status == "superseded"
            or delivery.target != member.identity
            or delivery.target_generation != member.generation
        ):
            raise HubError(ErrorCode.TARGET_CHANGED)
        if purpose == "ack":
            await self._authorize(pair, "ack", delivery.side)
        else:
            await self.identity.authorize_batch(pair, delivery)
        return await self._check_target(pair, delivery.side)

    async def _check_target(self, pair: Pair, side: str) -> SourceView:
        copies = await self._copies(pair.pair_id)
        left = await self._refresh(pair.left, copies, pair.pair_id)
        right = await self._refresh(pair.right, copies, pair.pair_id)
        if left.legacy_copy_issues or right.legacy_copy_issues:
            raise HubError(ErrorCode.LEGACY_COPY_UNRESOLVED)
        await self._check_projects(pair, left, right)
        if (
            not left.title
            or not right.title
            or left.title.strip() != right.title.strip()
            or pair.state != "active"
            or pair.project_scope is None
        ):
            raise HubError(ErrorCode.TARGET_CHANGED)
        return left if side == "left" else right

    async def prepare(self, pair_id: str, side: str) -> Delivery | None:
        async with self._lock:
            pair = await self.catalog.pair(pair_id)
            pair.member(side)

            async def write() -> Delivery | None:
                nonlocal pair
                if pair.state != "active":
                    raise HubError(ErrorCode.PAIRING_REQUIRED)
                authorization = await self._authorize(pair, "prepare", side)
                # Never create a replacement for a partial/unknown/reference batch.
                for pending in await self.catalog.deliveries(pair_id):
                    if pending.status not in ("confirmed", "superseded"):
                        if pending.side != side:
                            raise HubError(ErrorCode.DELIVERY_UNKNOWN)
                        await self._check_target(pair, side)
                        if pending.identity_probe_id == authorization.probe_id:
                            return pending
                        renewed = replace(
                            pending,
                            identity_probe_id=authorization.probe_id,
                            format_version=max(2, pending.format_version),
                            revision=pending.revision + 1,
                        )
                        await self.catalog.save(
                            pair,
                            pair.revision,
                            delivery=renewed,
                            expected_delivery=pending.revision,
                        )
                        return renewed
                copies = await self._copies(pair_id)
                left = await self._refresh(pair.left, copies, pair.pair_id)
                right = await self._refresh(pair.right, copies, pair.pair_id)
                await self._check_projects(pair, left, right)
                evidence_cache: EvidenceCache = {}
                for completed in await self.catalog.deliveries(pair_id):
                    member = pair.member(completed.side)
                    if (
                        completed.status == "confirmed"
                        and completed.target == member.identity
                        and completed.target_generation == member.generation
                    ):
                        await self._record_receipts(
                            pair,
                            completed,
                            left if completed.side == "left" else right,
                            evidence_cache,
                        )
                        pair = await self.catalog.pair(pair_id)
                copies = await self._copies(pair_id)
                updated = extend_pair(pair, left, right, copies)
                items = missing_items(updated, side)
                if not items:
                    await self.catalog.save(updated, pair.revision)
                    return None
                data, item_spans = self.codec.body(
                    tuple([(i.origin, i.kind, await self.objects.read(i.body)) for i in items])
                )
                body = await self.objects.put(data)
                delivery_id = self.ids.new()
                member = updated.member(side)
                chunks = []
                for index, (span, raw) in enumerate(
                    self.codec.split(data, delivery_id, member.identity)
                ):
                    part = await self.objects.put(raw)
                    envelope = self.codec.envelope(
                        delivery_id, asdict(member.identity), span, part, raw
                    )
                    envelope_ref = await self.objects.put(envelope)
                    chunks.append(
                        await self.files.publish(
                            delivery_id, index, span, part, envelope_ref, envelope
                        )
                    )
                observation = (
                    await self.capacity.observe(member.identity, member.snapshot, data)
                    if self.capacity is not None
                    else None
                )
                capacity = assess_capacity(
                    observation, member.identity, member.snapshot, self.hub.clock.now()
                )
                exclusions: list[Exclusion] = []
                for source_view, baseline in ((left, pair.left), (right, pair.right)):
                    exclusions.extend(
                        Exclusion(
                            source_view.snapshot,
                            issue.record,
                            "",
                            "before_confirmed_scope:" + issue.code,
                        )
                        for issue in source_view.blocking_issues
                        if issue.record is not None
                        and issue.start is not None
                        and issue.start < baseline.boundary
                    )
                    exclusions.extend(
                        Exclusion(item.snapshot, item.ordinal, item.pointer, "verified_transfer")
                        for item in source_view.items
                        if item.origin in copies
                    )
                    exclusions.extend(
                        Exclusion(source_view.snapshot, record, pointer, reason)
                        for record, pointer, reason in source_view.excluded
                    )
                    if pair.mode == "from_boundaries":
                        exclusions.extend(
                            Exclusion(
                                item.snapshot, item.ordinal, item.pointer, "before_confirmed_scope"
                            )
                            for item in source_view.items
                            if item.source_span.end <= baseline.boundary
                        )
                # No default runtime estimator has passed yet: production currently returns unknown.
                delivery = Delivery(
                    delivery_id,
                    pair_id,
                    side,
                    member.identity,
                    member.snapshot,
                    member.generation,
                    updated.revision,
                    items,
                    body,
                    tuple(chunks),
                    item_spans,
                    exclusions=tuple(exclusions),
                    capacity=capacity,
                    status="prepared" if capacity == "fits" else "waiting_user",
                    choice="full_body" if capacity == "fits" else None,
                    transform_version=2,
                    identity_probe_id=authorization.probe_id,
                    format_version=4,
                    warnings=tuple(sorted(set((*left.warnings, *right.warnings)))),
                )
                await self.catalog.save(updated, pair.revision, delivery=delivery)
                self._log("delivery_prepared", updated, delivery)
                return delivery

            return await self.hub.change((pair.left.lock_key, pair.right.lock_key), write)

    async def decide_capacity(self, delivery_id: str, revision: int, choice: str) -> Delivery:
        async with self._lock:
            delivery = await self.catalog.delivery(delivery_id)
            pair = await self.catalog.pair(delivery.pair_id)

            async def write() -> Delivery:
                if delivery.choice is not None and delivery.revision != revision:
                    if delivery.choice == choice and delivery.decided_revision == revision:
                        return delivery
                    raise HubError(ErrorCode.STALE_DECISION)
                if delivery.revision != revision or choice not in ("references", "pause"):
                    raise HubError(ErrorCode.STALE_DECISION)
                if delivery.status not in (
                    "waiting_user",
                    "blocked",
                    "delivery_unknown",
                    "partial",
                ):
                    raise HubError(ErrorCode.STALE_DECISION)
                # The offered choices never authorize silent overflow or an unvalidated compact API.
                await self._eligible_target(pair, delivery, "capacity")
                updated = replace(
                    delivery,
                    revision=delivery.revision + 1,
                    choice=choice,
                    decided_revision=revision,
                    status="prepared" if choice == "references" else "blocked",
                )
                await self.catalog.save(
                    pair,
                    pair.revision,
                    delivery=updated,
                    expected_delivery=delivery.revision,
                    decision=SyncDecision(
                        delivery.delivery_id,
                        "capacity_or_retry",
                        revision,
                        choice,
                        self.hub.clock.now(),
                    ),
                )
                self._log("delivery_choice_recorded", pair, updated)
                return updated

            return await self.hub.change((pair.left.lock_key, pair.right.lock_key), write)

    async def read_chunk(
        self, delivery_id: str, index: int, target_session: str
    ) -> tuple[Delivery, bytes]:
        """An explicit pull records an attempt only. It is never a receipt."""
        async with self._lock:
            delivery = await self.catalog.delivery(delivery_id)
            pair = await self.catalog.pair(delivery.pair_id)
            if target_session != delivery.target.session_id or not 0 <= index < len(
                delivery.chunks
            ):
                raise HubError(ErrorCode.INVALID_INPUT)

            async def read() -> tuple[Delivery, bytes]:
                if delivery.status in ("waiting_user", "blocked", "delivery_unknown"):
                    raise HubError(ErrorCode.DELIVERY_UNKNOWN)
                if delivery.status == "confirmed":
                    raise HubError(ErrorCode.ALREADY_CONFIRMED)
                await self._eligible_target(pair, delivery, "read")
                chunk = delivery.chunks[index]
                if any(
                    r.start <= chunk.span.start and r.end >= chunk.span.end
                    for r in delivery.received
                ):
                    raise HubError(ErrorCode.ALREADY_CONFIRMED)
                await self.files.verify(chunk)
                raw = await self.objects.read(chunk.envelope)
                updated = replace(delivery, status="receiving", revision=delivery.revision + 1)
                await self.catalog.save(
                    pair, pair.revision, delivery=updated, expected_delivery=delivery.revision
                )
                return updated, raw

            return await self.hub.change((pair.left.lock_key, pair.right.lock_key), read)

    async def reconcile(self, delivery_id: str) -> Delivery:
        async with self._lock:
            delivery = await self.catalog.delivery(delivery_id)
            pair = await self.catalog.pair(delivery.pair_id)

            async def write() -> Delivery:
                if delivery.status == "waiting_user" or delivery.choice == "pause":
                    raise HubError(ErrorCode.CAPACITY_CONFIRMATION)
                target = await self._eligible_target(pair, delivery, "ack")
                return await self._record_receipts(pair, delivery, target, {})

            return await self.hub.change((pair.left.lock_key, pair.right.lock_key), write)

    async def offer_chunk(self, delivery_id: str, index: int, target_session: str) -> Delivery:
        """Expose a verified native-read pointer without body in a control response."""
        delivery, chunks, _ = await self.offer_page(delivery_id, index, target_session, limit=1)
        if not chunks:
            raise HubError(ErrorCode.ALREADY_CONFIRMED)
        return delivery

    async def offer_page(
        self, delivery_id: str, start: int, target_session: str, *, limit: int = 16
    ) -> tuple[Delivery, tuple[Chunk, ...], int | None]:
        """Validate once per bounded pointer page; native reads still prove each chunk."""
        async with self._lock:
            delivery = await self.catalog.delivery(delivery_id)
            pair = await self.catalog.pair(delivery.pair_id)
            if (
                target_session != delivery.target.session_id
                or not 0 <= start < len(delivery.chunks)
                or not 1 <= limit <= 16
            ):
                raise HubError(ErrorCode.INVALID_INPUT)
            end = min(start + limit, len(delivery.chunks))
            chunks = tuple(
                c
                for c in delivery.chunks[start:end]
                if not any(
                    r.start <= c.span.start and r.end >= c.span.end for r in delivery.received
                )
            )
            next_start = end if end < len(delivery.chunks) else None

            async def offer() -> tuple[Delivery, tuple[Chunk, ...], int | None]:
                if delivery.status in ("waiting_user", "blocked", "delivery_unknown"):
                    raise HubError(ErrorCode.DELIVERY_UNKNOWN)
                if delivery.status == "confirmed":
                    raise HubError(ErrorCode.ALREADY_CONFIRMED)
                await self._eligible_target(pair, delivery, "offer")
                for chunk in chunks:
                    await self.files.verify(chunk)
                if delivery.status == "offered" or not chunks:
                    return delivery, chunks, next_start
                updated = replace(delivery, status="offered", revision=delivery.revision + 1)
                await self.catalog.save(
                    pair, pair.revision, delivery=updated, expected_delivery=delivery.revision
                )
                return updated, chunks, next_start

            return await self.hub.change((pair.left.lock_key, pair.right.lock_key), offer)

    async def recover(self) -> None:
        await self.catalog.recover()
        await self.hub.refresh_index()

    async def _record_receipts(
        self, pair: Pair, delivery: Delivery, target: SourceView, cache: EvidenceCache
    ) -> Delivery:
        # Cache only within this operation: later corruption must remain detectable.
        if target.snapshot not in cache:
            manifest, _, records = await self.archives.evidence(target.snapshot)
            cache[target.snapshot] = manifest, records
        manifest, records = cache[target.snapshot]
        selected = {a.ordinal for a in target.anchors}
        baseline = await self.archives.manifest(delivery.target_snapshot)
        evidence = tuple(
            (r, raw)
            for r, raw in records
            if r.ordinal in selected and r.position.start >= baseline.evidence.complete_end
        )
        envelopes = tuple([await self.objects.read(c.envelope) for c in delivery.chunks])
        found = self.receipt_reader.extract(delivery, manifest, evidence, envelopes)
        previous_ids = {r.evidence_id for r in await self.catalog.receipts(pair.pair_id)}
        fresh = tuple(r for r in found if r.evidence_id not in previous_ids)
        if not fresh and delivery.status in ("confirmed", "partial", "delivery_unknown"):
            return delivery
        updated = apply_receipts(delivery, fresh)
        credited = credit_pair(pair, updated)
        await self.catalog.save(
            credited,
            pair.revision,
            delivery=updated,
            expected_delivery=delivery.revision,
            receipts=fresh,
        )
        self._log("receipt_reconciled", credited, updated)
        return updated
