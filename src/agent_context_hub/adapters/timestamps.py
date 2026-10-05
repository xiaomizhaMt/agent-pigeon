"""Normalize explicit-offset native timestamps for display hints, not sync boundaries."""

from datetime import UTC, datetime


def utc_timestamp(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        instant = datetime.fromisoformat(value)
        if instant.tzinfo is None or instant.utcoffset() is None:
            return None
        return instant.astimezone(UTC).isoformat(timespec="microseconds")
    except ValueError, OverflowError:
        return None
