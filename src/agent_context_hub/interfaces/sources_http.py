"""Read-only catalog of both historical and on-demand sources."""

from collections.abc import Callable
from typing import Annotated

from fastapi import FastAPI, Query, Request

from agent_context_hub.application.archives import ArchiveService

from .session_messages_http import page_values


def source_routes(
    app: FastAPI, archives: ArchiveService, authorize: Callable[[Request], None]
) -> None:
    @app.get("/v1/sources")
    async def sources(
        request: Request,
        cursor: str | None = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
    ) -> dict[str, object]:
        authorize(request)
        values: list[dict[str, object]] = [
            {
                "source_key": item.source_key,
                "source": {
                    "endpoint": item.source.identity.endpoint,
                    "session_id": item.source.identity.session_id,
                    "project": str(item.source.project),
                    "title": item.source.title,
                    "source_format": item.source.source_format,
                },
                "capture_mode": item.capture_mode,
                "background_capture": False,
                "latest_snapshot": item.latest_snapshot,
                "snapshot_state": item.snapshot_state,
                "last_captured_at": item.last_captured_at,
                "last_checked": item.last_checked,
                "last_error": item.last_error,
            }
            for item in await archives.catalog.sources()
        ]
        selected, after = page_values(values, values, cursor, limit)
        return {
            "sources": selected,
            "total": len(values),
            "next_cursor": after,
            "background_capture": False,
        }
