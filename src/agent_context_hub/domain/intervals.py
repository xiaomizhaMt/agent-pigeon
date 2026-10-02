from .errors import ErrorCode, HubError
from .models import ByteRange, ConfirmedByteOffset


def merge_coverage(ranges: tuple[ByteRange, ...]) -> tuple[ByteRange, ...]:
    merged: list[ByteRange] = []
    for interval in sorted(ranges):
        if merged and interval.start <= merged[-1].end:
            previous = merged.pop()
            merged.append(ByteRange(previous.start, max(previous.end, interval.end)))
        else:
            merged.append(interval)
    return tuple(merged)


def advance_confirmed_prefix(
    start: ConfirmedByteOffset, received: tuple[ByteRange, ...]
) -> ConfirmedByteOffset:
    if type(start) is not int or start < 0:
        raise HubError(ErrorCode.INVALID_INPUT)
    cursor: int = start
    for interval in merge_coverage(received):
        if interval.start > cursor:
            break
        cursor = max(cursor, interval.end)
    return ConfirmedByteOffset(cursor)


def missing_ranges(required: ByteRange, received: tuple[ByteRange, ...]) -> tuple[ByteRange, ...]:
    missing: list[ByteRange] = []
    cursor = required.start
    for interval in merge_coverage(received):
        if interval.end <= cursor:
            continue
        if interval.start >= required.end:
            break
        if interval.start > cursor:
            missing.append(ByteRange(cursor, min(interval.start, required.end)))
        cursor = min(required.end, max(cursor, interval.end))
    if cursor < required.end:
        missing.append(ByteRange(cursor, required.end))
    return tuple(missing)
