from collections.abc import Callable
from dataclasses import asdict
from typing import Literal
from uuid import UUID

from fastapi import FastAPI, Request
from pydantic import BaseModel, ConfigDict, Field

from agent_context_hub.application.recovery import RecoveryService
from agent_context_hub.application.recovery_ports import RecoveryCatalog
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.recovery import NativeRecovery


class RecoveryChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int = Field(ge=1)
    choice: Literal["adopt_log", "cancel"]
    acknowledge_unresolved: bool = False
    order: Literal["left_first", "right_first"] | None = None


def summary(plan: NativeRecovery) -> dict[str, object]:
    return {
        "recovery_id": plan.recovery_id,
        "pair_id": plan.pair_id,
        "revision": plan.revision,
        "pair_revision": plan.pair_revision,
        "state": plan.state,
        "side": plan.side,
        "expires_at": plan.expires_at,
        "old_target": asdict(plan.old.identity),
        "new_target": asdict(plan.proposed.identity),
        "old_snapshot": plan.old_snapshot or plan.old.snapshot,
        "new_snapshot": plan.proposed.snapshot,
        "old_generation": plan.old.generation,
        "new_generation": plan.proposed.generation,
        "original_baseline_end": plan.old.baseline_end,
        "mapped_origins": len(plan.aliases),
        "pending_deliveries": plan.pending_deliveries,
        "order_required": plan.order_required,
        "selected_order": plan.selected_order,
        "project": asdict(plan.project),
        "old_receipts_credit_new_target": False,
        "warning": "旧日志和回执保留。新实例的正文接收另行核对；未决旧批次可能造成重复读取。",
    }


def recovery_routes(
    app: FastAPI,
    catalog: RecoveryCatalog,
    recovery: RecoveryService | None,
    authorize: Callable[[Request], None],
    panel: Callable[[Request], None],
) -> None:
    @app.get("/v1/sync/pairs/{pair_id}/recoveries")
    async def plans(pair_id: UUID, request: Request) -> dict[str, object]:
        authorize(request)
        return {"recoveries": [summary(p) for p in await catalog.plans(str(pair_id))]}

    @app.post("/v1/sync/pairs/{pair_id}/recovery")
    async def propose(pair_id: UUID, request: Request) -> dict[str, object]:
        authorize(request)
        if recovery is None:
            raise HubError(ErrorCode.RUNTIME_IDENTITY_REQUIRED)
        return summary(await recovery.propose(str(pair_id)))

    @app.post("/v1/sync/recoveries/{recovery_id}/decision")
    async def decide(
        recovery_id: UUID, data: RecoveryChoice, request: Request
    ) -> dict[str, object]:
        panel(request)
        if recovery is None:
            raise HubError(ErrorCode.RUNTIME_IDENTITY_REQUIRED)
        return summary(
            await recovery.decide(
                str(recovery_id),
                data.revision,
                data.choice,
                acknowledge_unresolved=data.acknowledge_unresolved,
                order=data.order,
            )
        )
