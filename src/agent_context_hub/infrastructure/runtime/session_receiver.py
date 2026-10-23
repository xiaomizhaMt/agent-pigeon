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

from .claude_peer import OwnClaudeRegistration
from .client import call, connection
from .paths import StoreLayout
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

    def registration(self) -> dict[str, object]:
        own = self._own.observe()
        return {
            "boot_id": self.boot_id,
            "desktop_id": own.desktop_id,
            "native_id": own.native_id,
            "registry_version": own.registry_version,
        }

    def view(self) -> dict[str, object]:
        return dict(self._state)

    async def tick(self) -> None:
        target = await asyncio.to_thread(connection, self.layout)
        if self._instance != target.instance_id:
            self._instance = target.instance_id
            self._lease = secrets.token_bytes(32)
            self._retry_after = 0.0
        if time.monotonic() < self._retry_after:
            return
        registration = await asyncio.to_thread(self.registration)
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

        presence = await request("/v2/messaging/receiver/presence", body)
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
        if not self._state["sending_enabled"]:
            return
        packet = await request("/v2/messaging/receiver/claim", body)
        ticket = packet.get("claim")
        if not isinstance(ticket, dict):
            return
        notification = packet.get("notification") is True
        session = ticket.get("recipient" if notification else "receiver")
        if not isinstance(session, dict) or session.get("actor_id") != registration["desktop_id"]:
            raise RouteError("receiver_identity_unverified")
        environment = dict(os.environ)
        environment.update(self._secrets)
        result = await run_route_child(
            {
                "action": "send",
                "session": session,
                "profile": presence.get("profile"),
                "item": ticket,
                "notification": notification,
                "parent_pid": os.getpid(),
                "service_runtime": str(self.layout.child("runtime.json")),
                "service_instance_id": target.instance_id,
            },
            environment=environment,
        )
        # Exactly one result report. Losing it is not permission to submit another frame.
        await request(
            "/v2/messaging/receiver/result",
            {
                **body,
                "item_id": ticket.get("notification_id" if notification else "request_id"),
                "permit_id": ticket.get("permit_id"),
                "notification": notification,
                "state": result.get("state", "unknown"),
                "reason": result.get("reason"),
            },
        )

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
