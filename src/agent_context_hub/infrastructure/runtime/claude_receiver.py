"""Opt-in MCP lifespan task. Publishes presence only; B1.2 has no claim or send path."""

import asyncio
import contextlib
import hashlib
import os
import secrets
import uuid
from pathlib import Path

from agent_context_hub.domain.errors import ErrorCode, HubError

from .claude_peer import OwnClaudeRegistration, OwnRegistration
from .client import call, connection
from .codec import mapping
from .files import finish_io
from .paths import StoreLayout


class ResidentClaudePeer:
    def __init__(self, layout: StoreLayout) -> None:
        self.layout = layout
        self._own = OwnClaudeRegistration(str(uuid.uuid4()), os.environ, Path.home())
        self._secret = secrets.token_bytes(32)
        self._instance: str | None = None
        self._baseline: OwnRegistration | None = None
        self._task: asyncio.Task[None] | None = None
        self._state: dict[str, object] = {"state": "starting", "sending_enabled": False}
        self._leases: tuple[object, ...] = ()

    def view(self) -> dict[str, object]:
        # A model-visible status never includes hashes, lease credentials or native endpoints.
        return dict(self._state)

    async def tick(self) -> bool:
        try:
            own = await finish_io(self._own.observe)
            if self._baseline is not None and own != self._baseline:
                raise HubError(ErrorCode.RUNTIME_IDENTITY_CHANGED)
            self._baseline = own
            target = await finish_io(lambda: connection(self.layout))
            if self._instance != target.instance_id:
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
                "sending_enabled": False,
            }
            return True
        except HubError as error:
            self._leases = ()
            self._state = {"state": error.code.value, "sending_enabled": False}
            # Never silently rebind a changed native session or continue an unverified process.
            return error.code in (
                ErrorCode.SERVICE_UNAVAILABLE,
                ErrorCode.RUNTIME_IDENTITY_UNVERIFIED,
            )
        except Exception:
            self._leases = ()
            self._state = {"state": "receiver_unavailable", "sending_enabled": False}
            return False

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
        self._leases, self._secret = (), b""
        self._state = {"state": "stopped", "sending_enabled": False}
        # No shutdown network request or reconnect. The Hub's presence expires within 20 s.
