"""Hub-side OS identity and native caller origin. Model tool schemas carry neither."""

import asyncio
import hashlib
import os
import time
from dataclasses import replace

from agent_context_hub.adapters.message_rounds import obj
from agent_context_hub.application.message_route_ports import RouteDirectory
from agent_context_hub.domain.message_routes import (
    CallerOrigin,
    ReceiverLeaseV2,
    RouteError,
    RouteSession,
    WakeCaller,
    session_key,
)
from agent_context_hub.domain.messaging_peers import ReceiverRuntime

from .antigravity_bridge import AntigravityBridge
from .claude_peer import WindowsPeerVerifier
from .route_sources import resolve_caller


class RouteCallerVerifier:
    def __init__(
        self,
        verifier: WindowsPeerVerifier,
        directory: RouteDirectory,
        instance_id: str,
        *,
        capture_identity: bool = False,
        extension: AntigravityBridge | None = None,
        relay_source: str | None = None,
    ) -> None:
        self.verifier, self.directory, self.instance_id = verifier, directory, instance_id
        self.extension = extension
        self.capture_identity = capture_identity
        self.relay_source = relay_source

    async def wake(self, port: int, native_id: str) -> WakeCaller:
        from . import claude_peer as native
        from . import windows_process as processes

        def identity() -> tuple[str, str]:
            owner = processes.connection_owner(port, self.verifier.server_port)
            process, cli, _ = native.claude_chain(processes.ancestry(owner))
            sid, actor, version = native.registration_identity(self.verifier.home, cli.pid)
            if (
                sid != native_id
                or processes.process_info(owner) != process
                or processes.process_sid(owner) != processes.process_sid(os.getpid())
            ):
                raise RouteError("runtime_identity_unverified")
            return actor, version

        actor, version = await asyncio.to_thread(identity)
        runtime = await self.verifier.claude_runtime(
            port,
            self.instance_id,
            actor,
            native_id,
            version,
        )
        session = await self.directory.identify(session_key("claude", actor))
        if session.native_id != native_id or session.endpoint != "claude":
            raise RouteError("runtime_identity_unverified")
        idle, _ = await self.verifier.claude_status(runtime, actor, native_id, time.time())
        key = ":".join(
            str(x)
            for x in (
                self.instance_id,
                runtime.generation.pid,
                runtime.generation.started_at,
                runtime.cli_pid,
                runtime.cli_started_at,
                runtime.desktop_pid,
                runtime.desktop_started_at,
            )
        )
        owner = "claude-hook:" + hashlib.sha256(key.encode()).hexdigest()
        return WakeCaller(
            session,
            owner,
            runtime.generation.started_at,
            runtime.generation.pid,
            idle,
        )

    async def _claude(
        self, port: int, body: dict[str, object]
    ) -> tuple[RouteSession, ReceiverRuntime]:
        desktop, native = str(body.get("desktop_id", "")), str(body.get("native_id", ""))
        runtime = await self.verifier.claude_runtime(
            port,
            str(body.get("boot_id", "")),
            desktop,
            native,
            str(body.get("registry_version", "")),
        )
        session = await self.directory.identify(session_key("claude", desktop))
        if (
            session.native_id != native
            or session.actor_id != desktop
            or session.endpoint != "claude"
        ):
            raise RouteError("runtime_identity_unverified")
        return session, runtime

    async def caller(
        self,
        port: int,
        metadata: dict[str, object],
        tool: str,
        arguments: dict[str, object],
        *,
        require_origin: bool = False,
    ) -> CallerOrigin:
        endpoint = metadata.get("endpoint")
        turn: str | None = None
        if self.extension and endpoint == self.extension.name:
            return await self.extension.caller(port, metadata, require_origin)
        if endpoint == "codex":
            await self.verifier.codex(port)
            actor, turn_value = metadata.get("thread_id"), metadata.get("turn_id")
            if not isinstance(actor, str) or not isinstance(turn_value, str):
                raise RouteError("caller_identity_unverified")
            turn = turn_value
        elif endpoint == "claude":
            registration = obj(metadata.get("registration"))
            session, _ = await self._claude(port, registration)
            if require_origin:
                return await self._origin(port, session, None, tool, arguments)
            return CallerOrigin(session, "", "", "unknown")
        else:
            raise RouteError("caller_identity_unverified")
        session = await self.directory.identify(session_key(str(endpoint), actor))
        if require_origin:
            return await self._origin(port, session, turn, tool, arguments)
        return CallerOrigin(session, turn or "", turn or "", "unknown")

    async def _origin(
        self,
        port: int,
        session: RouteSession,
        turn: str | None,
        tool: str,
        arguments: dict[str, object],
    ) -> CallerOrigin:
        origin = await resolve_caller(
            session, turn, tool, arguments, relay_source=self.relay_source
        )
        if not self.capture_identity:
            return origin
        from .auto_native import connection_context

        context = await asyncio.to_thread(
            connection_context, session.endpoint, port, self.verifier.server_port
        )
        return replace(origin, runtime_identity=context)

    async def presence(self, port: int, body: dict[str, object]) -> ReceiverLeaseV2:
        now = time.time()
        session, runtime = await self._claude(port, body)
        idle, updated = await self.verifier.claude_status(
            runtime, session.actor_id, session.native_id, now
        )
        lease_hash = body.get("lease_sha256")
        if (
            not isinstance(lease_hash, str)
            or len(lease_hash) != 64
            or any(c not in "0123456789abcdef" for c in lease_hash)
            or body.get("socket_matches") is not True
            or body.get("credential_present") is not True
        ):
            raise RouteError("receiver_identity_unverified")
        return ReceiverLeaseV2(
            session,
            str(body["boot_id"]),
            lease_hash,
            self.instance_id,
            now + 20,
            "running_idle" if idle is True else "running_busy" if idle is False else "unknown",
            updated,
            f"{runtime.generation.pid}:{runtime.generation.started_at}:{runtime.generation.instance_id}",
            runtime.versions,
        )
