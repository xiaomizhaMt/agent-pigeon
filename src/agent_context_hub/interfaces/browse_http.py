from collections.abc import Callable
from dataclasses import asdict
from typing import Annotated

from fastapi import FastAPI, Request
from pydantic import BaseModel, ConfigDict, Field

from agent_context_hub.application.browsing import BrowseService
from agent_context_hub.application.controls import ControlService
from agent_context_hub.domain.archive import RecordPointer
from agent_context_hub.domain.browsing import ExistingNote, SearchCursor
from agent_context_hub.domain.errors import ErrorCode, HubError

from .control_response import control_response


class PointerInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    snapshot_id: str
    ordinal: Annotated[int, Field(ge=1)]
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class NoteInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: Annotated[str, Field(min_length=1, max_length=2000)]
    evidence: Annotated[list[PointerInput], Field(min_length=1, max_length=32)]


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


class PackInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    snapshot_id: str
    branch: str = "all"
    notes: Annotated[list[NoteInput], Field(max_length=32)] = []
    start: Annotated[int, Field(ge=0)] = 0
    limit: Annotated[int, Field(ge=1, le=100)] = 20


def browse_routes(
    app: FastAPI,
    browsing: BrowseService,
    authorize: Callable[[Request], None],
    controls: ControlService | None = None,
) -> None:
    async def make_pack(data: PackInput) -> dict[str, object]:
        notes = tuple(
            ExistingNote(
                n.text, tuple(RecordPointer(p.snapshot_id, p.ordinal, p.sha256) for p in n.evidence)
            )
            for n in data.notes
        )
        return asdict(
            await browsing.pack(
                data.snapshot_id,
                branch=data.branch,
                notes=notes,
                start=data.start,
                limit=data.limit,
            )
        )

    @app.post("/v1/search")
    async def search(data: SearchInput, request: Request) -> dict[str, object]:
        authorize(request)
        cursor = SearchCursor(**data.cursor.model_dump()) if data.cursor else None
        result = asdict(
            await browsing.search(
                data.snapshot_id,
                data.query,
                branch=data.branch,
                cursor=cursor,
                limit=data.limit,
            )
        )
        return await control_response(controls, request, "search", data.model_dump(), result)

    @app.post("/v1/pack")
    async def pack(data: PackInput, request: Request) -> dict[str, object]:
        authorize(request)
        return await make_pack(data)

    @app.post("/v1/pack/verify")
    async def verify(data: dict[str, object], request: Request) -> dict[str, object]:
        authorize(request)
        try:
            inputs = PackInput.model_validate(
                {k: data[k] for k in ("snapshot_id", "branch", "notes", "start", "limit")}
            )
        except (KeyError, ValueError) as exc:
            raise HubError(ErrorCode.INVALID_INPUT) from exc
        expected = await make_pack(inputs)
        # JSON's list/tuple distinction is irrelevant; normalize through the transport encoder.
        from fastapi.encoders import jsonable_encoder

        if data != jsonable_encoder(expected):
            raise HubError(ErrorCode.INSUFFICIENT_EVIDENCE)
        return {
            "status": "verified",
            "snapshot_id": inputs.snapshot_id,
            "semantic_accuracy": "not_asserted",
            "delivery_receipt": False,
        }
