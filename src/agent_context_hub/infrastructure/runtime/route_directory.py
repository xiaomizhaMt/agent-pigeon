"""Verified local native conversations. Installation records do not restrict project membership."""

import asyncio
import re
import sqlite3
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Literal, cast

from agent_context_hub.adapters.projects import (
    logical_claude_path,
    windows_directory,
    workspace_key,
)
from agent_context_hub.domain.endpoints import MESSAGE_ENDPOINTS
from agent_context_hub.domain.errors import HubError
from agent_context_hub.domain.message_routes import (
    RouteError,
    RouteSession,
    session_key,
    split_session,
)
from agent_context_hub.domain.native_hooks import CurrentClient
from agent_context_hub.infrastructure.client_inventory import LocalInventory
from agent_context_hub.infrastructure.client_projects import LocalClientProjects, metadata_scope
from agent_context_hub.infrastructure.native_clients import LocalCurrentClients
from agent_context_hub.infrastructure.runtime.antigravity_bridge import AntigravityBridge
from agent_context_hub.infrastructure.runtime.claude_peer import last_permission
from agent_context_hub.infrastructure.runtime.native_paths import transcript_locator
from agent_context_hub.infrastructure.runtime.route_sources import records, source_path


class InstalledRouteDirectory:
    def __init__(
        self,
        clients: LocalCurrentClients,
        projects: tuple[str, ...],
        *,
        home: Path | None = None,
        extension: AntigravityBridge | None = None,
    ) -> None:
        self.clients = clients
        self.extension = extension
        self.metadata: LocalClientProjects = clients.projects
        self.projects = tuple(sorted(set(projects)))
        self.home = home or Path.home()
        if any(windows_directory(p) is None for p in self.projects):
            raise RouteError("configuration")

    def installed_projects(self) -> tuple[str, ...]:
        return self.projects

    async def identify(
        self,
        key: str,
        *,
        _metadata: CurrentClient | None = None,
        _include_permission: bool = True,
    ) -> RouteSession:
        with metadata_scope():
            return await self._identify(
                key, _metadata=_metadata, _include_permission=_include_permission,
            )

    async def _identify(
        self,
        key: str,
        *,
        _metadata: CurrentClient | None = None,
        _include_permission: bool = True,
    ) -> RouteSession:
        endpoint, actor = split_session(key)
        if not self.projects:
            raise RouteError("messaging_not_enabled")
        if MESSAGE_ENDPOINTS[endpoint].transport == "sidecar":
            if self.extension and self.extension.name == endpoint:
                return await self.extension.identify(actor)
            raise RouteError("endpoint_capability_missing")
        try:
            if _metadata is None:
                current = await self.clients.identify(endpoint, actor)
            else:
                current = _metadata
            directory = current.project.directory
            if current.identity.endpoint != endpoint:
                raise RouteError("session_identity_unverified")
            kind = cast(Literal["project", "projectless", "unknown"], current.project.kind)
            native = current.identity.session_id
            if endpoint == "codex":
                await asyncio.to_thread(self._codex_local, actor)
                path, activity = await asyncio.to_thread(self._codex_source, actor, directory or "")
                working = current.project.display_directory or directory or ""
            else:
                working, scratch = await asyncio.to_thread(
                    self._claude_workspace, actor, native, current
                )
                if scratch:
                    kind = "projectless"
                encoded = re.sub(r"[^a-zA-Z0-9]", "-", working)
                path = str(self.home / ".claude/projects" / encoded / (native + ".jsonl"))
                activity = 0.0
            value = RouteSession(
                key,
                endpoint,
                actor,
                native,
                "client-folder:" + str(directory)
                if kind == "project"
                else ("client-projectless" if kind == "projectless" else "client-project-unknown"),
                working,
                native,
                path,
                current.title,
                activity,
                project_kind=kind,
            )
            if not await asyncio.to_thread(lambda: source_path(value).is_file()):
                raise RouteError("source_unverified")
            if endpoint == "claude":
                activity = await asyncio.to_thread(lambda: source_path(value).stat().st_mtime)
                value = replace(value, last_activity=activity)
            if endpoint == "claude" and _include_permission:
                import time

                observed = await asyncio.to_thread(
                    last_permission, self.home, value.project_directory, native, time.time()
                )
                value = replace(
                    value, permission_mode=observed.mode, permission_at=observed.observed_at
                )
            return value
        except RouteError:
            raise
        except OSError, ValueError, sqlite3.Error, HubError:
            raise RouteError("session_identity_unverified") from None

    def _claude_workspace(
        self, actor: str, native: str, current: CurrentClient
    ) -> tuple[str, bool]:
        # Source identity is separate from A's stricter project-classification rules.
        # Only a unique local desktop mapping can select a log under .claude/projects.
        matches: list[tuple[str, bool]] = []
        seen: set[Path] = set()
        roots = self.metadata._roots()
        for root in roots:
            folder = root / "claude-code-sessions"
            for path in self.clients._matching(folder, actor):
                resolved = path.resolve()
                if resolved in seen:
                    continue
                seen.add(resolved)
                if not resolved.is_relative_to(folder.resolve()):
                    raise RouteError("source_unverified")
                data = self.metadata._read(path)
                raw = data.get("originCwd")
                normalized = windows_directory(raw)
                if (
                    data.get("sessionId") != actor
                    or data.get("cliSessionId") != native
                    or not isinstance(raw, str)
                    or normalized is None
                    or windows_directory(data.get("cwd")) != normalized
                    or data.child("isRemote") is not None
                    and data.get("isRemote") is not False
                    or current.project.workspace_key is not None
                    and (
                        workspace_key(logical_claude_path(normalized))
                        != current.project.workspace_key
                    )
                ):
                    raise RouteError("source_unverified")
                scratch_roots = [
                    logical_claude_path(str(p).replace("/", "\\").lower())
                    for candidate in roots
                    for p in [
                        candidate
                        / "scratch-workspaces"
                        / path.parent.parent.name
                        / path.parent.name
                    ]
                ]
                origin = logical_claude_path(normalized)
                realpath = windows_directory(data.get("gitAnchorsFolderRealpath"))
                scratch = (
                    any(origin.startswith(p.rstrip("\\") + "\\") for p in scratch_roots)
                    and realpath is not None
                    and logical_claude_path(realpath) == origin
                    and data.child("gitAnchors") is None
                    and data.child("scratchPromptRecents") is not None
                )
                matches.append((raw, scratch))
        if len(matches) != 1:
            raise RouteError("source_unverified")
        return matches[0]

    def _codex_local(self, actor: str) -> None:
        data = self.metadata._read(self.metadata.codex_state)
        hosts = data.child("thread-project-membership-host-ids")
        host = hosts.get(actor) if hosts is not None else None
        assignments = data.child("thread-project-assignments")
        assignment = assignments.child(actor) if assignments is not None else None
        if host not in (None, "local") or (
            assignment is not None and assignment.get("projectKind") != "local"
        ):
            raise RouteError("session_identity_unverified")

    def _codex_source(self, actor: str, directory: str) -> tuple[str, float]:
        database = self.metadata.codex_state.with_name("state_5.sqlite")
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as db:
            row = db.execute(
                "SELECT cwd,rollout_path,updated_at FROM threads WHERE id=?", (actor,)
            ).fetchone()
        # A local native thread ID and bounded native transcript root locate the source.
        # cwd is not required to equal a saved project or installation directory.
        if row is None or not isinstance(row[0], str) or windows_directory(row[0]) is None:
            raise RouteError("session_identity_unverified")
        path = Path(transcript_locator(row[1]))
        allowed = (database.parent / "sessions", database.parent / "archived_sessions")
        if not path.is_absolute() or not any(
            path.resolve().is_relative_to(p.resolve()) for p in allowed
        ):
            raise RouteError("source_unverified")
        return str(path), float(row[2] or 0)

    async def sessions(self) -> tuple[RouteSession, ...]:
        if not self.projects:
            return ()
        with metadata_scope():
            return await self._sessions()

    async def _sessions(self) -> tuple[RouteSession, ...]:
        inventory = await LocalInventory(self.metadata).inventory(timeout=2)
        if not any(c.complete for c in inventory.coverage):
            raise RouteError("session_inventory_unavailable", diagnostic=(
                "inventory_timeout" if "inventory_timeout" in inventory.issues
                else "inventory_incomplete"
            ))
        if "duplicate_inventory_identity" in inventory.issues:
            raise RouteError("session_inventory_unavailable", diagnostic="inventory_duplicate")
        output = []
        for member in inventory.members:
            if member.actor is None or member.identity is None or not member.fields_trusted:
                continue
            try:
                current = CurrentClient(
                    member.identity, member.project, member.title, member.title_state
                )
                output.append(
                    await self.identify(
                        session_key(member.endpoint, member.actor),
                        _metadata=current,
                        _include_permission=False,
                    )
                )
            except RouteError:
                continue
        if self.extension:
            output.extend(await self.extension.sessions())
        return tuple(output)


def codex_round_status(
    session: RouteSession, *, ended_by_restart: Callable[[float], bool] | None = None
) -> str:
    from agent_context_hub.adapters.message_rounds import obj

    data = records(session)
    latest: str | None = None
    started_at: float | None = None
    busy = False
    ended: set[str] = set()
    starts: set[str] = set()
    latest_known_time = 0.0
    restart_eligible = False
    for row, _ in data:
        if row.get("type") != "event_msg":
            continue
        value = obj(row.get("payload"))
        turn = value.get("turn_id")
        if not isinstance(turn, str) or not turn:
            continue
        if value.get("type") == "task_started":
            if turn in starts or turn in ended:
                continue  # Duplicate starts do not reopen a completed processing.
            starts.add(turn)
            stamp = row.get("timestamp")
            when = None
            if isinstance(stamp, str):
                try:
                    parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                    if parsed.tzinfo is not None and parsed.timestamp() > 0:
                        when = parsed.timestamp()
                except (ValueError, OverflowError, OSError):
                    pass
            # New native IDs remain active even if the clock moved backwards. In
            # that case timestamps cannot prove a restart, so do not use that path.
            restart_eligible = when is not None and when >= latest_known_time
            if when is not None:
                latest_known_time = max(latest_known_time, when)
            latest, started_at, busy = turn, when, True
        elif value.get("type") in ("task_complete", "turn_aborted"):
            ended.add(turn)
            if latest is None or latest == turn:
                latest, busy = turn, False
            # An old turn ending late cannot mark the newest active turn idle.
    if busy:
        if restart_eligible and started_at is not None and ended_by_restart is not None:
            try:
                if ended_by_restart(started_at):
                    return "running_idle"
            except Exception:
                pass  # Missing restart evidence never means idle.
        return "running_busy"
    return "running_idle" if latest is not None else "unknown"
