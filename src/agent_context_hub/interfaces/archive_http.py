import base64
from collections.abc import Callable
from dataclasses import asdict
from typing import Annotated
from uuid import UUID

from fastapi import FastAPI, Request
from pydantic import BaseModel, ConfigDict, Field

from agent_context_hub.application.archives import ArchiveService
from agent_context_hub.domain.archive import BrowseCursor, RecordPointer
from agent_context_hub.domain.errors import ErrorCode, HubError

from .presentation import overview_summary, selected_summary


class BrowseInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    snapshot_id: str
    branch: str = "all"
    next_index: Annotated[int, Field(ge=0)] = 0
    byte_offset: Annotated[int, Field(ge=0)] = 0
    limit: Annotated[int, Field(ge=1, le=100)] = 20


def encoded_bytes(raw: bytes) -> dict[str, object]:
    try:
        decoded: str | None = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        decoded = None
    return {
        "data_base64": base64.b64encode(raw).decode("ascii"),
        "utf8": decoded,
        "byte_length": len(raw),
    }


def archive_routes(
    app: FastAPI, archives: ArchiveService, authorize: Callable[[Request], None]
) -> None:

    @app.get("/v1/archive/selected")
    async def selected(request: Request) -> dict[str, object]:
        authorize(request)
        return {"selected": [selected_summary(i) for i in await archives.selected()]}

    @app.get("/v1/archive/snapshots/{snapshot_id}")
    async def manifest(snapshot_id: UUID, request: Request) -> dict[str, object]:
        authorize(request)
        return overview_summary(archives.overview(await archives.manifest(str(snapshot_id))))

    @app.get("/v1/archive/snapshots/{snapshot_id}/gaps")
    async def gaps(
        snapshot_id: UUID, request: Request, start: int = 0, limit: int = 20
    ) -> dict[str, object]:
        authorize(request)
        return asdict(await archives.gap_page(str(snapshot_id), start, limit))

    @app.get("/v1/archive/snapshots/{snapshot_id}/branches")
    async def branches(
        snapshot_id: UUID, request: Request, start: int = 0, limit: int = 20
    ) -> dict[str, object]:
        authorize(request)
        return asdict(await archives.branch_page(str(snapshot_id), start, limit))

    @app.get("/v1/archive/snapshots/{snapshot_id}/dependencies")
    async def dependencies(
        snapshot_id: UUID, request: Request, start: int = 0, limit: int = 20
    ) -> dict[str, object]:
        authorize(request)
        page = await archives.dependency_page(str(snapshot_id), start, limit)
        result = asdict(page)
        for item in result["items"]:
            item["pointer"] = (
                f"ach://{snapshot_id}/dependencies/{item['index']}/{item['sha256']}"
                if item["sha256"]
                else None
            )
        return result

    @app.post("/v1/archive/browse")
    async def browse(data: BrowseInput, request: Request) -> dict[str, object]:
        authorize(request)
        try:
            snapshot = str(UUID(data.snapshot_id))
        except ValueError as exc:
            raise HubError(ErrorCode.INVALID_INPUT) from exc
        page = await archives.read_session(
            snapshot,
            branch=data.branch,
            cursor=BrowseCursor(snapshot, data.branch, data.next_index, data.byte_offset),
            limit=data.limit,
        )
        result: dict[str, object] = {
            "snapshot_id": snapshot,
            "source_key": page.source_key,
            "source_generation": page.source_generation,
            "branch": page.branch,
            "records": [
                {
                    **asdict(r.record),
                    "pointer": f"ach://{snapshot}/records/{r.record.ordinal}/{r.record.sha256}",
                    "offset": r.offset,
                    "complete": r.complete,
                    **encoded_bytes(r.data),
                }
                for r in page.records
            ],
            "next_cursor": asdict(page.next_cursor) if page.next_cursor else None,
            "total": page.total,
            "gaps": [asdict(g) for g in page.gaps],
            "gap_summary": [asdict(g) for g in page.gap_summary],
            "gap_total": page.gap_total,
            "branch_total": page.branch_total,
            "next_branch_start": len(page.branches)
            if page.branch_total > len(page.branches)
            else None,
            "branches": [
                {"branch_id": b.branch_id, "record_count": len(b.records), "status": b.status}
                for b in page.branches
            ],
        }
        return result

    @app.get("/v1/archive/snapshots/{snapshot_id}/records/{ordinal}")
    async def read(
        snapshot_id: UUID,
        ordinal: int,
        sha256: str,
        request: Request,
        offset: int = 0,
        limit: int = 65536,
    ) -> dict[str, object]:
        authorize(request)
        page = await archives.read(
            RecordPointer(str(snapshot_id), ordinal, sha256), offset=offset, limit=limit
        )
        result: dict[str, object] = {
            "pointer": asdict(page.pointer),
            "offset": page.offset,
            "next_offset": page.next_offset,
            "total_bytes": page.total_bytes,
            **encoded_bytes(page.data),
        }
        return result

    @app.get("/v1/archive/snapshots/{snapshot_id}/dependencies/{index}")
    async def read_dependency(
        snapshot_id: UUID,
        index: int,
        sha256: str,
        request: Request,
        offset: int = 0,
        limit: int = 65536,
    ) -> dict[str, object]:
        authorize(request)
        manifest = await archives.manifest(str(snapshot_id))
        if not 0 <= index < len(manifest.dependencies):
            raise HubError(ErrorCode.INVALID_INPUT)
        dependency = manifest.dependencies[index]
        if dependency.sha256 != sha256:
            raise HubError(ErrorCode.INSUFFICIENT_EVIDENCE)
        raw = await archives.read_dependency(str(snapshot_id), index, offset=offset, limit=limit)
        stop = offset + len(raw)
        return {
            "offset": offset,
            "total_bytes": dependency.size,
            "next_offset": stop if stop < dependency.size else None,
            **encoded_bytes(raw),
        }

    @app.get("/v1/archive/snapshots/{snapshot_id}/verify")
    async def verify(
        snapshot_id: UUID, request: Request, check_source: bool = False
    ) -> dict[str, object]:
        authorize(request)
        return asdict(await archives.verify(str(snapshot_id), check_source=check_source))
