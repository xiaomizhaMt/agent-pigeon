from collections import defaultdict

from agent_context_hub.domain.archive import RecordInfo, RecordPointer, SnapshotManifest
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.recovery import InheritanceDifference, OriginAlias
from agent_context_hub.infrastructure.runtime.json_fields import JsonFields

from .sync_context import origin


class NativeInheritance:
    def differences(
        self,
        old: SnapshotManifest,
        old_records: tuple[tuple[RecordInfo, bytes], ...],
        new: SnapshotManifest,
        new_records: tuple[tuple[RecordInfo, bytes], ...],
    ) -> tuple[InheritanceDifference, ...]:
        def index(
            records: tuple[tuple[RecordInfo, bytes], ...],
        ) -> dict[str, list[tuple[RecordInfo, bytes]]]:
            result: dict[str, list[tuple[RecordInfo, bytes]]] = defaultdict(list)
            for record, raw in records:
                if record.native_id is not None:
                    result[record.native_id].append((record, raw))
            return result

        a, b = index(old_records), index(new_records)
        result = []
        allowed = {
            "sessionId",
            "slug",
            "promptId",
            "parentUuid",
            "message",
            "attachment",
            "timestamp",
            "type",
            "uuid",
            "cwd",
            "isSidechain",
            "userType",
            "version",
        }
        for identifier in sorted(a.keys() & b.keys()):
            before, before_raw = a[identifier][0]
            after, after_raw = b[identifier][0]
            ambiguous = len(a[identifier]) != 1 or len(b[identifier]) != 1
            if (
                not ambiguous
                and before_raw == after_raw
                and before.native_session_id == after.native_session_id
                and before.parts == after.parts
            ):
                continue
            left, right = (
                JsonFields(before_raw.decode("utf-8")).root,
                JsonFields(after_raw.decode("utf-8")).root,
            )
            left_keys, right_keys = set(left.keys()), set(right.keys())
            changed = []
            for key in left_keys & right_keys:
                x, y = left.child(key), right.child(key)
                assert x is not None and y is not None
                if x.document.text[x.start : x.end] != y.document.text[y.start : y.end]:
                    changed.append(key if key in allowed else "other_field")
            result.append(
                InheritanceDifference(
                    RecordPointer(old.snapshot_id, before.ordinal, before.sha256),
                    RecordPointer(new.snapshot_id, after.ordinal, after.sha256),
                    tuple(sorted(set(changed))) or ("record_bytes",),
                    tuple(
                        sorted(k if k in allowed else "other_field" for k in right_keys - left_keys)
                    ),
                    tuple(
                        sorted(k if k in allowed else "other_field" for k in left_keys - right_keys)
                    ),
                    ambiguous,
                )
            )
        return tuple(result)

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
