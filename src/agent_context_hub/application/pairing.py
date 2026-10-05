"""First-pair history suggestions over frozen archives; never synchronization authority."""

from collections.abc import Callable
from dataclasses import dataclass

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.projects import matching_projects
from agent_context_hub.domain.sync import BoundSource

from .sync import SyncService


@dataclass(frozen=True)
class HistoryHint:
    snapshot: str
    ordinary_parts: int
    last_record_at: str | None
    blockers: tuple[str, ...]


@dataclass(frozen=True)
class PairRecommendation:
    pair_id: str
    revision: int
    suggested_choice: str | None
    reason: str
    left: HistoryHint
    right: HistoryHint
    requires_confirmation: bool = True
    timestamp_is_sync_boundary: bool = False
    current_window: str = "unknown"


async def _hint(
    sync: SyncService, member: BoundSource, normalize: Callable[[str | None], str | None]
) -> HistoryHint:
    # Use only the immutable proposal snapshot, without rescanning client files,
    # parsing current client metadata, persisting bodies, or collecting identity.
    manifest, projection, records = await sync.archives.evidence(member.snapshot)
    controls = await sync.identity.controls(manifest, records)
    bridge = await sync.controls.origins(manifest, records) if sync.controls else frozenset()
    view, _ = sync.codec.render(
        manifest, projection, records, member.branch, frozenset(), controls, bridge
    )
    last = max((item.ordinal for item in view.items), default=None)
    timestamp = next((record.timestamp for record, _ in records if record.ordinal == last), None)
    return HistoryHint(member.snapshot, len(view.items), normalize(timestamp), view.blockers)


async def recommend_pair(
    sync: SyncService,
    pair_id: str,
    revision: int,
    *,
    normalize_timestamp: Callable[[str | None], str | None],
) -> PairRecommendation:
    pair = await sync.catalog.pair(pair_id)
    if pair.state != "proposed" or pair.revision != revision:
        raise HubError(ErrorCode.STALE_DECISION)
    left = await _hint(sync, pair.left, normalize_timestamp)
    right = await _hint(sync, pair.right, normalize_timestamp)
    choice: str | None = None
    if (
        pair.left_project is None
        or pair.right_project is None
        or not matching_projects(pair.left_project, pair.right_project)
    ):
        reason = "project_unavailable"
    elif left.blockers or right.blockers:
        reason = "history_unresolved"
    elif not left.ordinary_parts and not right.ordinary_parts:
        choice, reason = "from_boundaries", "both_histories_empty"
    elif not left.ordinary_parts:
        choice, reason = "full_to_left", "left_history_empty"
    elif not right.ordinary_parts:
        choice, reason = "full_to_right", "right_history_empty"
    else:
        # Both histories may contain independent work. Timestamps are display-only;
        # the user must explicitly choose the initial scope in this case.
        reason = "both_histories_present"
    # A parallel decision must not leave a now-obsolete hint looking current.
    if await sync.catalog.pair(pair_id) != pair:
        raise HubError(ErrorCode.STALE_DECISION)
    return PairRecommendation(pair.pair_id, pair.revision, choice, reason, left, right)
