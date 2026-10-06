from collections.abc import Callable
from dataclasses import asdict

from fastapi import FastAPI, Request

from agent_context_hub.application.inventory import InventoryDiagnosis, InventoryService
from agent_context_hub.domain.errors import ErrorCode, HubError


def inventory_routes(
    app: FastAPI, inventory: InventoryService, authorize: Callable[[Request], None]
) -> None:
    def summary(diagnosis: InventoryDiagnosis) -> dict[str, object]:
        current = diagnosis.current
        return {
            "diagnosis_id": diagnosis.diagnosis_id,
            "scope_id": diagnosis.scope_id,
            "pair_id": diagnosis.pair_id,
            "inventory_version": diagnosis.observation.version,
            "observed_at": diagnosis.observation.observed_at,
            "expires_at": diagnosis.observation.observed_at + inventory.hub.index_ttl,
            "current": {
                "endpoint": current.endpoint,
                "identity": asdict(current.identity) if current.identity else None,
                "actor_id": current.actor,
                "title": current.title,
                "title_state": current.title_state.value,
                "project_kind": current.project.kind,
                "project_name": current.project.name,
            },
            "outcome": diagnosis.decision.kind,
            "reason": diagnosis.decision.reason,
            "complete": diagnosis.observation.value.complete,
            "relevant_complete": diagnosis.decision.kind in ("unrelated", "unique", "ambiguous"),
            "candidate_count": diagnosis.candidate_total,
            "problem_count": diagnosis.problem_total,
            "retained_problem_count": len(diagnosis.decision.problems),
            "problems_truncated": diagnosis.problem_total > len(diagnosis.decision.problems),
        }

    @app.get("/v1/inventory/diagnostics")
    async def diagnostics(request: Request, start: int = 0, limit: int = 20) -> dict[str, object]:
        authorize(request)
        if start < 0 or not 1 <= limit <= 100:
            raise HubError(ErrorCode.INVALID_INPUT)
        values = tuple(reversed(tuple(inventory.diagnoses.values())))
        end = min(start + limit, len(values))
        return {
            "items": [summary(d) for d in values[start:end]],
            "total": len(values),
            "next_start": end if end < len(values) else None,
        }

    @app.get("/v1/inventory/diagnostics/{diagnosis_id}")
    async def diagnostic(
        diagnosis_id: str, request: Request, start: int = 0, limit: int = 20
    ) -> dict[str, object]:
        authorize(request)
        if start < 0 or not 1 <= limit <= 100:
            raise HubError(ErrorCode.INVALID_INPUT)
        found = next(
            (d for d in inventory.diagnoses.values() if d.diagnosis_id == diagnosis_id), None
        )
        if found is None:
            raise HubError(ErrorCode.NOT_FOUND)
        problems = found.decision.problems
        end = min(start + limit, len(problems))
        return {
            **summary(found),
            "items": [asdict(p) for p in problems[start:end]],
            "total": len(problems),
            "next_start": end if end < len(problems) else None,
        }

    @app.post("/v1/inventory/refresh")
    async def refresh(request: Request) -> dict[str, object]:
        authorize(request)
        observation = await inventory.capture()
        value = observation.value
        expires_at = observation.observed_at + inventory.hub.index_ttl
        now = inventory.hub.clock.now()
        return {
            **asdict(value),
            # Keep the original members shape usable; unresolved native mappings
            # are explicit additional rows, never invented native identities.
            "members": [asdict(m) for m in value.members if m.identity is not None],
            "unverified_members": [asdict(m) for m in value.members if m.identity is None],
            "observed_at": observation.observed_at,
            "expires_at": expires_at,
            "expires_in_seconds": max(0.0, expires_at - now)
            if now >= observation.observed_at
            else 0.0,
            "native_hook_enabled": False,
            "selected_archives_changed": False,
            "inventory_version": observation.version,
        }
