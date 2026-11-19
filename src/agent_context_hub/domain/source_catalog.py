"""Read-only archive catalog metadata, independent of background capture policy."""

from dataclasses import dataclass
from typing import Literal

from .models import SourceSession
from .record_sources import RecordSource


@dataclass(frozen=True)
class ArchiveSourceInfo:
    source_key: str
    source: SourceSession | RecordSource
    capture_mode: Literal["continuous", "on_demand"]
    latest_snapshot: str | None
    snapshot_state: Literal["none", "present", "pruned", "missing"]
    last_captured_at: float | None
    last_checked: float | None
    last_error: str | None
