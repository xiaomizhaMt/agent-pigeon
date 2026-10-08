import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from typing import TypeVar

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.gating import (
    GateContext,
    GateDecision,
    GateSnapshot,
    evaluate_gate,
    review_projects,
)
from agent_context_hub.domain.inventory import InventoryRead, inventory_projects, merge_inventory
from agent_context_hub.domain.inventory_types import HookScope
from agent_context_hub.domain.models import (
    NativeIdentity,
    ProjectKey,
    RequestId,
    ReviewRequest,
    UserDecision,
)

from .ports import Clock, Diagnostics, GateIndexPort, Identifiers, StatePort, StateView

T = TypeVar("T")


class HubService:
    """Serializes state/index changes; cancellation never implies a write did not happen."""

    def __init__(
        self,
        state: StatePort,
        index: GateIndexPort,
        clock: Clock,
        ids: Identifiers,
        diagnostics: Diagnostics,
        *,
        index_ttl: float = 30.0,
    ) -> None:
        self.state = state
        self.index = index
        self.clock = clock
        self.ids = ids
        self.diagnostics = diagnostics
        self.index_ttl = index_ttl
        self._lock = asyncio.Lock()
        self._operations: set[asyncio.Task[object]] = set()
        self._closing = False
        self._inventory: InventoryRead | None = None
        self._inventory_at = 0.0
        self.native_scopes: tuple[HookScope, ...] = ()
        self.legacy_configuration = ""

    def _log(self, event: str, **identifiers: str | int) -> None:
        try:
            self.diagnostics.record(event, **identifiers)
        except Exception:
            # Diagnostic availability cannot change an already determined gate/decision.
            pass

    def _snapshot(self, view: StateView, pending: tuple[ProjectKey, ...] = ()) -> GateSnapshot:
        projects = review_projects(view.projects, view.requests)
        expires = self.clock.now() + self.index_ttl
        fresh = False
        if self._inventory is not None:
            fresh = 0 <= self.clock.now() - self._inventory_at < self.index_ttl
            projects = merge_inventory(projects, inventory_projects(self._inventory), fresh)
            if fresh:
                expires = min(expires, self._inventory_at + self.index_ttl)
        return GateSnapshot(
            view.store_id,
            view.generation,
            expires,
            projects,
            pending,
            format_version=4 if self.native_scopes else 2,
            published_at=self.clock.now(),
            inventory=self._inventory if self._inventory is not None and fresh else None,
            native_scopes=self.native_scopes,
            legacy_bindings=view.legacy_bindings,
            legacy_configuration=self.legacy_configuration,
        )

    async def set_inventory(
        self, value: InventoryRead, *, observed_at: float | None = None
    ) -> None:
        async with self._lock:
            self._inventory = value
            self._inventory_at = self.clock.now() if observed_at is None else observed_at
            await self._publish(await self.state.view())
        self._log("inventory_observed", complete=int(value.complete), members=len(value.members))

    async def _publish(self, view: StateView, pending: tuple[ProjectKey, ...] = ()) -> None:
        try:
            await self.index.publish(self._snapshot(view, pending))
        except OSError as exc:
            raise HubError(ErrorCode.INDEX_UNAVAILABLE) from exc

    async def start(self) -> None:
        await self.state.open()
        await self.refresh_index()

    async def refresh_index(self) -> None:
        async with self._lock:
            await self._publish(await self.state.view())

    async def _refresh_after_write(self, request_id: RequestId) -> None:
        """Under the mutation lock, re-project persisted state without changing its outcome."""
        try:
            await self._publish(await self.state.view())
        except HubError, OSError:
            # Keep the previously published conservative gate. Heartbeat/restart will retry.
            # Never restore an old in-memory view when a failed commit has an unknown outcome.
            self._log("index_refresh_pending", request_id=request_id)

    async def view(self) -> StateView:
        if self._closing:
            raise HubError(ErrorCode.SERVICE_UNAVAILABLE)
        return await self.state.view()

    async def gate(self, context: GateContext) -> GateDecision:
        async with self._lock:
            view = await self.view()
            decision = evaluate_gate(
                context, self._snapshot(view), now=self.clock.now(), store_id=view.store_id
            )
        self._log("gate", allowed=int(decision.allowed))
        return decision

    async def _keep_running(self, operation: Coroutine[object, object, T]) -> T:
        if self._closing:
            operation.close()
            raise HubError(ErrorCode.SERVICE_UNAVAILABLE)
        task = asyncio.create_task(operation)
        # The task set holds strong references until completion, including disconnected callers.
        self._operations.add(task)

        def finished(done: asyncio.Task[T]) -> None:
            self._operations.discard(done)
            if not done.cancelled():
                done.exception()  # consume a disconnected caller's error without logging its body

        task.add_done_callback(finished)
        return await asyncio.shield(task)

    async def request_diagnostic(self) -> ReviewRequest:
        request = ReviewRequest(
            RequestId(self.ids.new()),
            ProjectKey("diagnostic"),
            "确认流程检查",
            "这是本机确认流程的检查请求，不连接、配对或同步任何真实会话。",
            (NativeIdentity("diagnostic", "confirmation-check"),),
            self.clock.now(),
        )
        return await self._keep_running(self._create(request))

    async def _create(self, request: ReviewRequest) -> ReviewRequest:
        async with self._lock:
            before = await self.state.view()
            # This publication must succeed before the authoritative mutation is submitted.
            await self._publish(before, (request.project,))
            try:
                await self.state.create_request(request, before.generation)
            except Exception:
                await self._refresh_after_write(request.request_id)
                raise
            await self._refresh_after_write(request.request_id)
        self._log("request_created", request_id=request.request_id)
        return request

    async def decide(self, request_id: RequestId, revision: int, choice: str) -> ReviewRequest:
        if choice not in ("confirm", "dismiss") or type(revision) is not int or revision < 1:
            raise HubError(ErrorCode.INVALID_INPUT)
        decision = UserDecision(request_id, revision, choice, self.clock.now())
        return await self._keep_running(self._decide(decision))

    async def _decide(self, decision: UserDecision) -> ReviewRequest:
        async with self._lock:
            request = await self.state.get_request(decision.request_id)
            before = await self.state.view()
            await self._publish(before, (request.project,))
            try:
                resolved = await self.state.decide(decision, before.generation)
            except Exception:
                await self._refresh_after_write(decision.request_id)
                raise
            await self._refresh_after_write(decision.request_id)
        self._log("decision_recorded", request_id=decision.request_id)
        return resolved

    async def close(self) -> None:
        self._closing = True
        if self._operations:
            await asyncio.gather(*tuple(self._operations), return_exceptions=True)
        await self.state.close()

    async def change(
        self, project: ProjectKey | tuple[ProjectKey, ...], operation: Callable[[], Awaitable[T]]
    ) -> T:
        """One coordinator owns conservative publication for every authoritative mutation."""

        async def guarded() -> T:
            async with self._lock:
                before = await self.state.view()
                await self._publish(before, project if isinstance(project, tuple) else (project,))
                try:
                    return await operation()
                finally:
                    await self._refresh_after_write(RequestId("sync"))

        return await self._keep_running(guarded())
