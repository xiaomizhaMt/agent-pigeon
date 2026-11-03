"""Receiver-local registration checks and Hub-side OS/metadata verification.

Only the receiver reads its inherited native credential or registry socket field.
The Hub resolves the HTTP connection owner and client metadata independently.
"""

import asyncio
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from agent_context_hub.adapters.version_numbers import same_version

from agent_context_hub.adapters.projects import windows_directory
from agent_context_hub.application.native_ports import CurrentClients
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.message_tasks import ReceiverReadiness
from agent_context_hub.domain.messaging import ProcessGeneration, native_uuid
from agent_context_hub.domain.messaging_peers import (
    PeerDescriptor,
    PermissionObservation,
    ReceiverRuntime,
    ReceiverSnapshot,
)

from .json_fields import JsonFields
from .source_files import native_read_path
from .windows_process import ProcessInfo, ancestry, connection_owner, process_info, unverified


class LocalPeerMetadata:
    def __init__(self, clients: CurrentClients) -> None:
        self.clients = clients

    async def identify(self, endpoint: str, actor_id: str) -> PeerDescriptor:
        value = await self.clients.identify(endpoint, actor_id)
        return PeerDescriptor(
            endpoint, actor_id, value.identity.session_id, value.title, value.project
        )


def claude_chain(chain: tuple[ProcessInfo, ...]) -> tuple[ProcessInfo, ProcessInfo, ProcessInfo]:
    if (
        len(chain) != 3
        or chain[0].name not in ("python.exe", "pythonw.exe", "agent-context-hub.exe")
        or chain[1].name != "claude.exe"
        or chain[2].name != "claude.exe"
        or not chain[1].version
        or not chain[2].version
        or not chain[0].started_at >= chain[1].started_at >= chain[2].started_at
    ):
        raise unverified()
    return chain[0], chain[1], chain[2]


def checked_path(path: Path) -> Path:
    if any(p.is_symlink() or p.is_junction() for p in (path, *path.parents)):
        raise unverified()
    return path


def registration_identity(home: Path, cli_pid: int) -> tuple[str, str, str]:
    """Hub verifier: decode only public identity fields from this exact ancestor's JSON.

    Do not extract messagingSocketPath or open a .key. Caller-supplied session IDs
    alone would let a different Claude MCP process impersonate the selected receiver.
    """
    if type(cli_pid) is not int or not 0 < cli_pid < 2**32:
        raise unverified()
    path = checked_path(home / ".claude" / "sessions" / f"{cli_pid}.json")
    try:
        with path.open("rb") as stream:
            raw = stream.read(65537)
        if len(raw) > 65536:
            raise unverified()
        data = JsonFields(raw.decode("utf-8")).root
        sid, host, version = data.get("sessionId"), data.get("hostSessionId"), data.get("version")
        cwd = data.get("cwd")
        if (
            data.get("pid") != cli_pid
            or data.get("entrypoint") != "claude-desktop"
            or not isinstance(sid, str)
            or not native_uuid(sid)
            or not isinstance(host, str)
            or not native_uuid(host, desktop=True)
            or not isinstance(version, str)
            or len(version) > 80
            or not isinstance(cwd, str)
            or windows_directory(cwd) is None
        ):
            raise unverified()
        assert isinstance(sid, str) and isinstance(host, str)
        return sid, host, version
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError) as exc:
        raise unverified() from exc


def permission_from_tail(raw: bytes, native_id: str, now: float) -> PermissionObservation:
    """A last observed mode, never a promise of the current mode. No desktop-field fallback."""
    for line in reversed(raw.splitlines(keepends=True)):
        if not line.endswith(b"\n"):
            continue
        try:
            row = json.loads(line)
            if (
                not isinstance(row, dict)
                or row.get("type") != "user"
                or row.get("sessionId") != native_id
                or row.get("isSidechain") is True
                or "permissionMode" not in row
            ):
                continue
            message = row.get("message")
            if not isinstance(message, dict) or message.get("role") != "user":
                continue
            if "toolUseResult" in row or "sourceToolAssistantUUID" in row:
                continue
            mode, stamp = row.get("permissionMode"), row.get("timestamp")
            if not isinstance(mode, str) or not isinstance(stamp, str):
                return PermissionObservation()
            when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if when.tzinfo is None or not 0 < when.timestamp() <= now:
                return PermissionObservation()
            return PermissionObservation(mode, when.timestamp(), "native_prompt_record")
        except ValueError, TypeError, UnicodeError, HubError:
            continue
    return PermissionObservation()


def last_permission(home: Path, cwd: str, native_id: str, now: float) -> PermissionObservation:
    # Native project encoding is a format-specific optional observation. If it changes,
    # show unknown; never search other sessions or trust the desktop permission field.
    if not native_uuid(native_id):
        return PermissionObservation()
    name = re.sub(r"[^a-zA-Z0-9]", "-", cwd)
    path = home / ".claude" / "projects" / name / (native_id + ".jsonl")
    try:
        path = native_read_path(path)
        checked_path(path)
        with path.open("rb") as stream:
            stream.seek(0, 2)
            end = stream.tell()
            stream.seek(max(0, end - 131072))
            if end > 131072:
                stream.readline(131072)  # Discard the partial first record.
            raw = stream.read(131072)
        return permission_from_tail(raw, native_id, now)
    except OSError, ValueError, HubError:
        return PermissionObservation()


@dataclass(frozen=True)
class OwnRegistration:
    desktop_id: str
    native_id: str
    registry_version: str
    runtime: ReceiverRuntime


class OwnClaudeRegistration:
    def __init__(self, boot_id: str, environment: Mapping[str, str], home: Path) -> None:
        self.boot_id, self.environment, self.home = boot_id, environment, home

    def observe(self) -> OwnRegistration:
        process, cli, desktop = claude_chain(ancestry(os.getpid()))
        # Exactly one JSON for our verified direct ancestor. Never read/glob a .key file.
        path = checked_path(self.home / ".claude" / "sessions" / f"{cli.pid}.json")
        try:
            with path.open("rb") as stream:
                raw = stream.read(65537)
            if len(raw) > 65536:
                raise unverified()
            row = json.loads(raw)
            if not isinstance(row, dict):
                raise unverified()
            sid, host, cwd = row.get("sessionId"), row.get("hostSessionId"), row.get("cwd")
            version = row.get("version")
            if (
                row.get("pid") != cli.pid
                or row.get("entrypoint") != "claude-desktop"
                or not isinstance(cwd, str)
                or windows_directory(cwd) is None
                or not isinstance(sid, str)
                or not native_uuid(sid)
                or not isinstance(host, str)
                or not native_uuid(host, desktop=True)
                or not isinstance(version, str)
                or not same_version(cli.version, version)
                or not self.environment.get("CLAUDE_CODE_MESSAGING_TOKEN")
                or not self.environment.get("CLAUDE_CODE_MESSAGING_SOCKET")
                or row.get("messagingSocketPath")
                != self.environment.get("CLAUDE_CODE_MESSAGING_SOCKET")
            ):
                raise unverified()
            if sid != self.environment.get(
                "CLAUDE_CODE_SESSION_ID"
            ) or host != self.environment.get("CLAUDE_CODE_HOST_SESSION_ID"):
                raise HubError(ErrorCode.RUNTIME_IDENTITY_CHANGED)
            if process_info(process.pid) != process or process_info(cli.pid) != cli:
                raise unverified()
            assert isinstance(sid, str) and isinstance(host, str)
            assert cli.version is not None and desktop.version is not None
            return OwnRegistration(
                host,
                sid,
                version,
                ReceiverRuntime(
                    ProcessGeneration(process.pid, process.started_at, self.boot_id),
                    cli.pid,
                    cli.started_at,
                    desktop.pid,
                    desktop.started_at,
                    (version, cli.version, desktop.version),
                ),
            )
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            raise unverified() from exc


class WindowsPeerVerifier:
    def __init__(self, metadata: LocalPeerMetadata, server_port: int, home: Path) -> None:
        self.metadata, self.server_port, self.home = metadata, server_port, home

    async def codex(self, client_port: int) -> None:
        def check() -> None:
            owner = connection_owner(client_port, self.server_port)
            chain = ancestry(owner)
            if not chain or not any(p.name == "codex.exe" for p in chain):
                raise HubError(ErrorCode.CALLER_ENDPOINT_NOT_ALLOWED)
            if process_info(owner) != chain[0]:
                raise unverified()

        await asyncio.to_thread(check)

    async def claude_runtime(
        self,
        client_port: int,
        boot_id: str,
        desktop_id: str,
        native_id: str,
        registry_version: str,
    ) -> ReceiverRuntime:
        def check() -> ReceiverRuntime:
            owner = connection_owner(client_port, self.server_port)
            process, cli, desktop = claude_chain(ancestry(owner))
            if (
                registration_identity(self.home, cli.pid)
                != (native_id, desktop_id, registry_version)
                or not same_version(cli.version, registry_version)
                or process_info(owner) != process
            ):
                raise unverified()
            assert cli.version is not None and desktop.version is not None
            return ReceiverRuntime(
                ProcessGeneration(owner, process.started_at, boot_id),
                cli.pid,
                cli.started_at,
                desktop.pid,
                desktop.started_at,
                (registry_version, cli.version, desktop.version),
            )

        return await asyncio.to_thread(check)

    async def receiver(
        self,
        client_port: int,
        boot_id: str,
        desktop_id: str,
        native_id: str,
        registry_version: str,
        now: float,
    ) -> ReceiverSnapshot:
        runtime = await self.claude_runtime(
            client_port, boot_id, desktop_id, native_id, registry_version
        )
        peer = await self.metadata.identify("claude", desktop_id)
        if peer.native_id != native_id:
            raise HubError(ErrorCode.RUNTIME_IDENTITY_CHANGED)
        permission = PermissionObservation()
        # This is an exact native log, selected by verified desktop metadata, not a caller path.
        if peer.project.display_directory:
            permission = await asyncio.to_thread(
                last_permission, self.home, peer.project.display_directory, native_id, now
            )
        return ReceiverSnapshot(peer, runtime, permission)

    async def claude_status(
        self,
        runtime: ReceiverRuntime,
        desktop_id: str,
        native_id: str,
        now: float,
    ) -> tuple[bool | None, float | None]:
        def check() -> tuple[bool | None, float | None]:
            path = checked_path(self.home / ".claude/sessions" / f"{runtime.cli_pid}.json")
            try:
                with path.open("rb") as stream:
                    raw = stream.read(65537)
                if len(raw) > 65536:
                    raise unverified()
                row = JsonFields(raw.decode("utf-8")).root
                if (row.get("sessionId"), row.get("hostSessionId")) != (native_id, desktop_id):
                    raise HubError(ErrorCode.RUNTIME_IDENTITY_CHANGED)
                status, stamp = row.get("status"), row.get("statusUpdatedAt")
                if not isinstance(status, str) or type(stamp) not in (int, float):
                    return None, None
                assert isinstance(stamp, (int, float))
                when = stamp / 1000
                if not 0 < when <= now:
                    return None, None
                return status == "idle", when
            except (OSError, ValueError, TypeError, RecursionError) as exc:
                raise unverified() from exc

        return await asyncio.to_thread(check)

    async def readiness(
        self,
        client_port: int,
        boot_id: str,
        desktop_id: str,
        native_id: str,
        registry_version: str,
        now: float,
    ) -> ReceiverReadiness:
        snapshot = await self.receiver(
            client_port, boot_id, desktop_id, native_id, registry_version, now
        )
        idle, updated = await self.claude_status(snapshot.runtime, desktop_id, native_id, now)
        return ReceiverReadiness(snapshot, idle, now, updated)
