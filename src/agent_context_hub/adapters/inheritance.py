from collections import defaultdict

from agent_context_hub.domain.archive import RecordInfo, SnapshotManifest
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.recovery import OriginAlias

from .sync_context import origin


class NativeInheritance:
    def aliases(
        self,
        old: SnapshotManifest,
        old_records: tuple[RecordInfo, ...],
        new: SnapshotManifest,
        new_records: tuple[RecordInfo, ...],
        *,
        prefix_inherited: bool = False,
    ) -> tuple[OriginAlias, ...]:
        if old.source.source_format != "claude" or new.source.source_format != "claude":
            raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
        previous: dict[str, list[RecordInfo]] = defaultdict(list)
        current: dict[str, list[RecordInfo]] = defaultdict(list)
        for record in old_records:
            if record.native_id is not None:
                previous[record.native_id].append(record)
        for record in new_records:
            if record.native_id is not None:
                current[record.native_id].append(record)
        aliases: list[OriginAlias] = []
        if prefix_inherited:
            for before, after in zip(old_records, new_records, strict=False):
                if before.position.end > old.evidence.complete_end:
                    break
                if (
                    before.position != after.position
                    or before.sha256 != after.sha256
                    or before.native_session_id != after.native_session_id
                    or before.parts != after.parts
                ):
                    raise HubError(ErrorCode.INSUFFICIENT_EVIDENCE)
                aliases.extend(
                    OriginAlias(origin(new, after, part.pointer), origin(old, before, part.pointer))
                    for part in after.parts
                )
        for identifier in sorted(previous.keys() & current.keys()):
            a, b = previous[identifier], current[identifier]
            if len(a) != 1 or len(b) != 1:
                raise HubError(ErrorCode.INSUFFICIENT_EVIDENCE)
            before, after = a[0], b[0]
            if (
                before.sha256 != after.sha256
                or before.native_session_id != after.native_session_id
                or before.parts != after.parts
            ):
                raise HubError(ErrorCode.INSUFFICIENT_EVIDENCE)
            aliases.extend(
                OriginAlias(origin(new, after, part.pointer), origin(old, before, part.pointer))
                for part in after.parts
            )
        return tuple(dict.fromkeys(aliases))
