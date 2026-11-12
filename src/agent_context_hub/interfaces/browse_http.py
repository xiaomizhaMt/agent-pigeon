from collections.abc import Callable
from dataclasses import asdict
from typing import Annotated

from fastapi import FastAPI, Request
from pydantic import BaseModel, ConfigDict, Field

from agent_context_hub.application.browsing import BrowseService
from agent_context_hub.domain.browsing import SearchCursor


class SearchCursorInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    snapshot_id: str
    branch: str
    query_sha256: str
    record_index: Annotated[int, Field(ge=0)]
    match_index: Annotated[int, Field(ge=0)] = 0


class SearchInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    snapshot_id: str
    query: Annotated[str, Field(min_length=1, max_length=512)]
    branch: str = "all"
    cursor: SearchCursorInput | None = None
    limit: Annotated[int, Field(ge=1, le=100)] = 20


def browse_routes(
    app: FastAPI, browsing: BrowseService, authorize: Callable[[Request], None]
) -> None:

    @app.post("/v1/search")
    async def search(data: SearchInput, request: Request) -> dict[str, object]:
        authorize(request)
        cursor = SearchCursor(**data.cursor.model_dump()) if data.cursor else None
        result = asdict(
            await browsing.search(
                data.snapshot_id, data.query, branch=data.branch, cursor=cursor, limit=data.limit
            )
        )
        return result
