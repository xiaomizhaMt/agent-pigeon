"""MCP presence and optional one-child delivery controller. Dispatch is opt-in at composition."""

import asyncio
import contextlib
import hashlib
import json
import os
import secrets
import uuid
from dataclasses import asdict
from pathlib import Path

from pydantic import TypeAdapter

from agent_context_hub.application.message_task_ports import MessageWorker
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.message_acceptance import MessageAcceptance
from agent_context_hub.domain.message_tasks import WriteTicket

from .claude_peer import OwnClaudeRegistration, OwnRegistration
from .client import Connection, call, connection
from .codec import mapping
from .files import finish_io
from .paths import StoreLayout


class ResidentClaudePeer:
    def __init__(
        self,
        layout: StoreLayout,
        *,
        worker: MessageWorker | None = None,
        acceptance: MessageAcceptance | None = None,
    ) -> None:
        self.layout = layout
        self._own = OwnClaudeRegistration(str(uuid.uuid4()), os.environ, Path.home())
        self._secret = secrets.token_bytes(32)
        self._instance: str | None = None
        self._baseline: OwnRegistration | None = None
        self._task: asyncio.Task[None] | None = None
        self._state: dict[str, object] = {"state": "starting", "sending_enabled": False}
        self._leases: tuple[object, ...] = ()
        self._worker = worker
        self._acceptance = acceptance
        self._delivery: asyncio.Task[None] | None = None

    def view(self) -> dict[str, object]:
        # A model-visible status never includes hashes, lease credentials or native endpoints.
        return dict(self._state)

    async def tick(self) -> bool:
        try:
            if self._acceptance is not None and (
                self._own.environment.get("CLAUDE_CODE_SESSION_ID"),
                self._own.environment.get("CLAUDE_CODE_HOST_SESSION_ID"),
            ) != (self._acceptance.receiver_native_id, self._acceptance.receiver_desktop_id):
                self._state = {"state": "outside_acceptance_scope", "sending_enabled": False}
                return False  # Other project sessions don't inspect/register/claim anything.
            own = await finish_io(self._own.observe)
            if (
                self._acceptance is not None
                and own.runtime.versions != self._acceptance.claude_versions
            ):
                raise HubError(ErrorCode.CONFIGURATION)
            if self._baseline is not None and own != self._baseline:
                raise HubError(ErrorCode.RUNTIME_IDENTITY_CHANGED)
            self._baseline = own
            target = await finish_io(lambda: connection(self.layout))
            if self._instance != target.instance_id:
                await self._stop_delivery()
                self._secret = secrets.token_bytes(32)
                self._leases = ()
                self._instance = target.instance_id
            body = {
                "boot_id": own.runtime.generation.instance_id,
                "desktop_id": own.desktop_id,
                "native_id": own.native_id,
                "registry_version": own.registry_version,
                "lease_sha256": hashlib.sha256(self._secret).hexdigest(),
                "socket_matches": True,
                "credential_present": True,
            }
            response = mapping(
                await finish_io(
                    lambda: call(
                        target,
                        "/v1/messaging/receiver/presence",
                        post=True,
                        payload=body,
                        timeout=3,
                        total_timeout=5,
                        control="mcp",
                    )
                )
            )
            leases = response.get("leases")
            if not isinstance(leases, list) or response.get("instance_id") != self._instance:
                raise HubError(ErrorCode.SCHEMA_MISMATCH)
            self._leases = tuple(leases)
            self._state = {
                "state": "online" if leases else "awaiting_panel",
                "candidate_id": response.get("candidate_id"),
                "sending_enabled": self._worker is not None
                and response.get("dispatch_available") is True,
            }
            if (
                self._state["sending_enabled"]
                and self._leases
                and (self._delivery is None or self._delivery.done())
            ):
                self._delivery = asyncio.create_task(
                    self._deliver(target, own, self._secret, self._leases)
                )
            return True
        except HubError as error:
            await self._stop_delivery()
            self._leases = ()
            self._state = {"state": error.code.value, "sending_enabled": False}
            # Never silently rebind a changed native session or continue an unverified process.
            return error.code in (
                ErrorCode.SERVICE_UNAVAILABLE,
                ErrorCode.RUNTIME_IDENTITY_UNVERIFIED,
            )
        except Exception:
            await self._stop_delivery()
            self._leases = ()
            self._state = {"state": "receiver_unavailable", "sending_enabled": False}
            return False

    async def _deliver(
        self,
        target: Connection,
        own: OwnRegistration,
        lease_secret: bytes,
        leases: tuple[object, ...],
    ) -> None:
        async def ask(path: str, body: dict[str, object]) -> dict[str, object]:
            return mapping(
                await finish_io(
                    lambda: call(
                        target,
                        path,
                        post=True,
                        payload=body,
                        timeout=3,
                        total_timeout=5,
                        control="mcp",
                        receiver_token=lease_secret,
                    )
                )
            )

        try:
            for item in leases:
                if self._instance != target.instance_id or self._worker is None:
                    return
                lease = mapping(item)
                body: dict[str, object] = {
                    "boot_id": own.runtime.generation.instance_id,
                    "desktop_id": own.desktop_id,
                    "native_id": own.native_id,
                    "registry_version": own.registry_version,
                    "binding_id": lease["binding_id"],
                    "lease_id": lease["lease_id"],
                    "service_instance_id": target.instance_id,
                }
                claimed = (await ask("/v1/messaging/receiver/claim", body)).get("claim")
                if claimed is None:
                    continue
                claim = mapping(claimed)
                request_id, claim_id = str(claim["request_id"]), str(claim["claim_id"])
                body["claim_id"] = claim_id
                result = await ask(f"/v1/messaging/receiver/tasks/{request_id}/permit", body)
                if result.get("ticket") is None:
                    return
                # Decode owned data strictly, including the original process generation.
                ticket = TypeAdapter(WriteTicket).validate_json(
                    json.dumps(result["ticket"]), strict=True, extra="forbid"
                )
                if (
                    ticket.request_id != request_id
                    or ticket.claim_id != claim_id
                    or ticket.service_instance_id != target.instance_id
                    or ticket.receiver.runtime != own.runtime
                ):
                    raise HubError(ErrorCode.RUNTIME_IDENTITY_CHANGED)
                report = await self._worker.run(ticket)
                self._state["last_execution_state"] = report.state
                await ask(
                    f"/v1/messaging/receiver/tasks/{request_id}/result", {**body, **asdict(report)}
                )
                return  # At most one executor per poll; no frame is retried after any error.
        except Exception:
            # A lost claim/permit/result response is not permission to retry native I/O.
            self._state["last_execution_state"] = "unknown_after_claim"

    async def _stop_delivery(self) -> None:
        if self._delivery is not None:
            self._delivery.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._delivery
            self._delivery = None

    async def _run(self) -> None:
        while await self.tick():
            await asyncio.sleep(5)

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self._stop_delivery()
        self._leases, self._secret = (), b""
        self._state = {"state": "stopped", "sending_enabled": False}
        # No shutdown network request or reconnect. The Hub's presence expires within 20 s.
