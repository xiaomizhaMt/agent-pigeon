"""Routine metadata is deliberately smaller than explicitly requested archive bytes."""

import hashlib
from dataclasses import asdict

from agent_context_hub.application.archives import SnapshotOverview
from agent_context_hub.domain.archive import SelectedSource
from agent_context_hub.domain.models import SourceSession


def source_summary(source: SourceSession) -> dict[str, object]:
    return {
        "identity": asdict(source.identity),
        "title": source.title,
        "source_format": source.source_format,
        "session_ids": source.session_ids,
        "location": "omitted_from_metadata",
    }


def selected_summary(selected: SelectedSource) -> dict[str, object]:
    return {
        "source_key": selected.source_key,
        "source": source_summary(selected.source),
        "latest": selected.latest,
        "last_checked": selected.last_checked,
        "last_error": selected.last_error,
    }


def overview_summary(overview: SnapshotOverview) -> dict[str, object]:
    result = asdict(overview)
    result["source"] = source_summary(overview.source)
    return result


def locator_key(locator: str) -> str:
    return hashlib.sha256(locator.encode("utf-8", errors="surrogatepass")).hexdigest()
