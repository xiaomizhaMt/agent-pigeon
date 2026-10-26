"""Claude's own resident receiver. No enrollment or binding; one child per native permit."""

import asyncio
import contextlib
import hashlib
import os
import secrets
import time
from pathlib import Path
from uuid import uuid4

from agent_context_hub.adapters.message_rounds import obj
from agent_context_hub.domain.message_routes import RouteError
from agent_context_hub.domain.messaging import native_uuid

from .claude_peer import OwnClaudeRegistration
from .client import call, connection
from .paths import StoreLayout
from .receiver_reports import ReceiverDiagnostics, outcome
from .route_child import run_route_child


class SessionClaudeReceiver:
    def __init__(self, layout: StoreLayout) -> None:
        self.layout = layout
        self.boot_id = str(uuid4())
        keys = (
            "CLAUDE_CODE_MESSAGING_TOKEN",
            "CLAUDE_CODE_MESSAGING_SOCKET",
            "CLAUDE_CODE_SESSION_ID",
            "CLAUDE_CODE_HOST_SESSION_ID",
        )
        self._secrets = {key: os.environ.pop(key, "") for key in keys}
        self._own = OwnClaudeRegistration(self.boot_id, self._secrets, Path.home())
        self._lease = secrets.token_bytes(32)
        self._instance: str | None = None
        self._task: asyncio.Task[None] | None = None
        self._state: dict[str, object] = {"state": "starting", "sending_enabled": False}
        self._retry_after = 0.0
        self._pending_result: dict[str, object] | None = None
        self._attempted: set[str] = set()
        self._diagnostics = ReceiverDiagnostics(layout, self.boot_id)

    def registration(self) -> dict[str, object]:
        own = self._own.observe()
        return {
            "boot_id": self.boot_id,
            "desktop_id": own.desktop_id,
            "native_id": own.native_id,
            "registry_version": own.registry_version,
        }

    def view(self) -> dict[str, object]:
        return {**self._state, "result_pending": self._pending_result is not None}

    async def _audit(
        self, stage: str, *, item_id: object = None, permit_id: object = None,
        result: dict[str, object] | None = None, error: BaseException | None = None,
        elapsed_ms: float | None = None,
    ) -> None:
        # Audit I/O must not use up the native permit's execution window.
        try:
            await asyncio.wait_for(
                asyncio.to_thread(
                    self._diagnostics.record, stage, item_id=item_id, permit_id=permit_id,
                    result=result, error=error, elapsed_ms=elapsed_ms,
                ), .25
            )
        except TimeoutError:
            pass

    async def tick(self) -> None:
        target = await asyncio.to_thread(connection, self.layout)
        if self._instance != target.instance_id:
            self._instance = target.instance_id
            self._lease = secrets.token_bytes(32)
            self._retry_after = 0.0
        if time.monotonic() < self._retry_after:
            return
        try:
            registration = await asyncio.to_thread(self.registration)
        except Exception as error:
            await self._early("registration_failed", error=error)
            raise
        body = {
            **registration,
            "lease_sha256": hashlib.sha256(self._lease).hexdigest(),
            "socket_matches": True,
            "credential_present": True,
        }

        async def request(path: str, payload: dict[str, object]) -> dict[str, object]:
            return obj(
                await asyncio.to_thread(
                    call,
                    target,
                    path,
                    post=True,
                    payload=payload,
                    timeout=3,
                    total_timeout=5,
                    control="mcp",
                    receiver_token=self._lease,
                )
            )

        try:
            presence = await request("/v2/messaging/receiver/presence", body)
        except Exception as error:
            await self._early("presence_rejected", error=error, registration=registration)
            raise
        if presence.get("instance_id") != target.instance_id:
            raise RouteError("service_instance_changed")
        if presence.get("state") in ("outside_installed_project", "messaging_not_enabled"):
            self._state = {"state": presence["state"], "sending_enabled": False}
            self._retry_after = time.monotonic() + 60
            return
        self._state = {
            "state": "online",
            "sending_enabled": presence.get("sending_enabled") is True,
        }
        await self._early("presence_ok", registration=registration)
        async def report() -> None:
            assert self._pending_result is not None
            try:
                reply = await request(
                    "/v2/messaging/receiver/result", {**body, **self._pending_result}
                )
                if reply.get("state") != "recorded":
                    raise RouteError("receiver_report_unacknowledged")
            except Exception as error:
                await self._audit("report_failed", error=error)
                raise
            self._pending_result = None
            await self._audit("reported")

        # A lost HTTP acknowledgement only retries the same result, never the native operation.
        # Reports remain admissible while new delivery is paused or after a Hub restart.
        if self._pending_result is not None:
            await report()
            return
        if not self._state["sending_enabled"]:
            return
        started = time.monotonic()
        try:
            packet = await request("/v2/messaging/receiver/claim", body)
        except Exception as error:
            await self._audit(
                "claim_failed", error=error,
                elapsed_ms=round((time.monotonic() - started) * 1000, 2),
            )
            raise
        ticket = packet.get("claim")
        if not isinstance(ticket, dict):
            if packet.get("reason") == "receiver_claim_expired":
                await self._audit("claim_expired")
            return
        notification = packet.get("notification") is True
        session = ticket.get("recipient" if notification else "receiver")
        if not isinstance(session, dict) or session.get("actor_id") != registration["desktop_id"]:
            raise RouteError("receiver_identity_unverified")
        item_id = ticket.get("notification_id" if notification else "request_id")
        permit_id = ticket.get("permit_id")
        if not isinstance(item_id, str) or not native_uuid(item_id) or (
            not isinstance(permit_id, str) or not native_uuid(permit_id)
        ):
            raise RouteError("permit_unavailable")
        if permit_id in self._attempted:
            raise RouteError("receiver_permit_already_attempted")
        self._attempted.add(permit_id)
        await self._audit("claimed", item_id=item_id, permit_id=permit_id)
        environment = dict(os.environ)
        environment.update(self._secrets)
        try:
            result = outcome(await run_route_child(
                {
                    "action": "send", "session": session, "profile": presence.get("profile"),
                    "item": ticket, "notification": notification, "parent_pid": os.getpid(),
                    "service_runtime": str(self.layout.child("runtime.json")),
                    "service_instance_id": target.instance_id,
                },
                environment=environment,
            ))
        except asyncio.CancelledError:
            await self._audit(
                "worker_cancelled",
                result={"state": "unknown", "reason": "worker_cancelled"},
            )
            raise
        except Exception as error:
            result = {"state": "unknown", "reason": "worker_result_unavailable"}
            await self._audit("worker_failed", error=error)
        self._pending_result = {
            "item_id": item_id, "permit_id": permit_id, "notification": notification, **result,
        }
        await self._audit("worker_result", result=result)
        await report()

    async def _early(
        self, stage: str, *, error: BaseException | None = None,
        registration: dict[str, object] | None = None,
    ) -> None:
        try:
            await asyncio.wait_for(asyncio.to_thread(
                self._diagnostics.early, stage, error=error, registration=registration,
            ), .25)
        except Exception:
            pass

    async def start(self) -> None:
        async def run() -> None:
            while True:
                try:
                    await self.tick()
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    self._state = {
                        "state": error.code
                        if isinstance(error, RouteError)
                        else "receiver_unavailable",
                        "sending_enabled": False,
                    }
                await asyncio.sleep(2)

        if self._task is None:
            self._task = asyncio.create_task(run())

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        self._secrets.clear()
