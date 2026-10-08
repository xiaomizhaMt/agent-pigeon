from collections.abc import Callable
from dataclasses import asdict
from uuid import UUID

from fastapi import FastAPI, Request
from pydantic import BaseModel, ConfigDict, Field

from agent_context_hub.application.legacy import LegacyService
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.legacy import binding_desktop, legacy
from agent_context_hub.domain.sync import Pair


class RetireInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int = Field(ge=1)
    guard_revision: int = Field(ge=0)


def legacy_routes(
    app: FastAPI,
    service: LegacyService,
    authorize: Callable[[Request], None],
    panel: Callable[[Request], None],
) -> None:
    def bounds(start: int, limit: int) -> None:
        if start < 0 or not 1 <= limit <= 100:
            raise HubError(ErrorCode.INVALID_INPUT)

    async def summary(pair: Pair) -> dict[str, object]:
        binding = next(
            (b for b in await service.catalog.bindings() if b.pair_id == pair.pair_id), None
        )
        actor = binding_desktop(binding, service.configuration) if binding else None
        pending = bool(binding and binding.proposal)
        return {
            "pair_id": pair.pair_id,
            "revision": pair.revision,
            "guard_revision": binding.guard_revision
            if binding
            else (pair.retirement.guard_revision if pair.retirement else 0),
            "state": pair.state,
            "recorded_title": pair.title,
            "members": [
                {
                    "endpoint": b.identity.endpoint,
                    "session_id": b.identity.session_id,
                    "recorded_title": pair.title,
                }
                for b in (pair.left, pair.right)
            ],
            "association_status": "verified"
            if actor
            else (service.resolution_issues.get(pair.pair_id, "unresolved")),
            "desktop_id": actor,
            "impact": "none"
            if pair.state == "retired"
            else ("members_only" if pending or actor else "all_unbound_claude"),
            "pristine_proposal": pending,
            "can_retire": legacy(pair) and pair.state == "active" and not pending,
            "last_sync_at": None,
            "last_sync_time_status": "not_recorded",
            "retirement": asdict(pair.retirement) if pair.retirement else None,
        }

    @app.get("/v1/legacy/pairs")
    async def pairs(request: Request, start: int = 0, limit: int = 20) -> dict[str, object]:
        authorize(request)
        bounds(start, limit)
        values = tuple(p for p in await service.pairs.pairs() if legacy(p) or p.state == "retired")
        end = min(len(values), start + limit)
        return {
            "items": [await summary(p) for p in values[start:end]],
            "total": len(values),
            "next_start": end if end < len(values) else None,
        }

    @app.post("/v1/legacy/refresh")
    async def refresh(request: Request) -> dict[str, object]:
        authorize(request)
        await service.resolve(force=True)
        return {"refreshed": True, "sync_authorized": False}

    @app.post("/v1/legacy/pairs/{pair_id}/retire")
    async def retire(pair_id: UUID, value: RetireInput, request: Request) -> dict[str, object]:
        panel(request)
        result = await service.retire(str(pair_id), value.revision, value.guard_revision)
        return await summary(result)

    @app.get("/v1/legacy/checks/{check_id}")
    async def check(
        check_id: UUID, request: Request, start: int = 0, limit: int = 20
    ) -> dict[str, object]:
        authorize(request)
        bounds(start, limit)
        value = next((v for v in service.checks.values() if v.check_id == str(check_id)), None)
        if value is None:
            raise HubError(ErrorCode.NOT_FOUND)
        end = min(len(value.pair_ids), start + limit)
        return {
            "check_id": value.check_id,
            "scope_id": value.scope_id,
            "observed_at": value.observed_at,
            "reason": "legacy_pair_unresolved",
            "items": [
                await summary(await service.pairs.pair(i)) for i in value.pair_ids[start:end]
            ],
            "total": len(value.pair_ids),
            "next_start": end if end < len(value.pair_ids) else None,
        }

    @app.get("/v1/legacy/successors/{pair_id}")
    async def successor(
        pair_id: UUID, request: Request, start: int = 0, limit: int = 20
    ) -> dict[str, object]:
        authorize(request)
        bounds(start, limit)
        pair = await service.pairs.pair(str(pair_id))
        end = min(len(pair.successor_issues), start + limit)
        return {
            "pair_id": pair.pair_id,
            "revision": pair.revision,
            "predecessor_pair_ids": pair.predecessors,
            "blocked_reason": "legacy_copy_unresolved" if pair.successor_issues else None,
            "items": [asdict(v) for v in pair.successor_issues[start:end]],
            "total": len(pair.successor_issues),
            "next_start": end if end < len(pair.successor_issues) else None,
            "range_warnings": [
                "from_boundaries_skips_unsynced_old_work",
                "full_history_may_repeat",
            ],
            "new_receipts_from_predecessors": False,
        }
