"""Native metadata directory limited by installed projects, without membership decisions."""

import asyncio
import os
import re
import sqlite3
from dataclasses import replace
from pathlib import Path

from agent_context_hub.adapters.projects import windows_directory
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
from agent_context_hub.infrastructure.runtime.claude_peer import last_permission
from agent_context_hub.infrastructure.runtime.native_paths import transcript_locator
from agent_context_hub.infrastructure.runtime.route_sources import records


class InstalledRouteDirectory:
    def __init__(
        self,
        clients: LocalCurrentClients,
        projects: tuple[str, ...],
        *,
        home: Path | None = None,
    ) -> None:
        self.clients = clients
        self.metadata: LocalClientProjects = clients.projects
        self.projects = tuple(sorted(set(projects)))
        self.home = home or Path.home()
        self._installed = {windows_directory(p) for p in self.projects}
        if None in self._installed:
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
        endpoint, actor = split_session(key)
        try:
            if _metadata is None:
                with metadata_scope():
                    current = await self.clients.identify(endpoint, actor)
            else:
                current = _metadata
            directory = current.project.directory
            if current.project.kind != "project" or directory not in self._installed:
                raise RouteError("outside_installed_project")
            assert directory is not None
            native = current.identity.session_id
            if endpoint == "codex":
                path, activity = await asyncio.to_thread(self._codex_source, actor, directory)
            else:
                encoded = re.sub(
                    r"[^a-zA-Z0-9]", "-", current.project.display_directory or directory
                )
                path = str(self.home / ".claude/projects" / encoded / (native + ".jsonl"))
                activity = await asyncio.to_thread(
                    lambda: Path(path).stat().st_mtime if Path(path).exists() else 0.0
                )
            value = RouteSession(
                key,
                endpoint,
                actor,
                native,
                "client-folder:" + directory,
                current.project.display_directory or directory,
                native,
                path,
                current.title,
                activity,
            )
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

    def _codex_source(self, actor: str, directory: str) -> tuple[str, float]:
        database = self.metadata.codex_state.with_name("state_5.sqlite")
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as db:
            row = db.execute(
                "SELECT cwd,rollout_path,updated_at FROM threads WHERE id=?", (actor,)
            ).fetchone()
        # Project membership came from native project metadata above; a managed
        # worktree can legitimately have a different cwd from its saved project root.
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
            inventory = await LocalInventory(self.metadata).inventory(timeout=2)
        if not any(c.complete for c in inventory.coverage):
            raise RouteError("session_inventory_unavailable")
        if "duplicate_inventory_identity" in inventory.issues:
            raise RouteError("session_inventory_unavailable")
        output = []
        for member in inventory.members:
            if (
                member.actor is None
                or member.identity is None
                or not member.fields_trusted
                or member.project.directory not in self._installed
            ):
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
        return tuple(output)


def codex_round_status(session: RouteSession) -> str:
    from agent_context_hub.adapters.message_rounds import obj

    data = records(session)
    active: set[str] = set()
    recognized = False
    for row, _ in data:
        value = obj(row.get("payload"))
        turn = value.get("turn_id")
        if not isinstance(turn, str):
            continue
        if value.get("type") == "task_started":
            active.add(turn)
            recognized = True
        elif value.get("type") in ("task_complete", "turn_aborted"):
            active.discard(turn)
            recognized = True
    if active:
        return "running_busy"
    return "running_idle" if recognized else "unknown"


def project_installations(values: tuple[str, ...]) -> tuple[str, ...]:
    result = []
    for value in values:
        normalized = windows_directory(value)
        if normalized is None or not Path(value).is_absolute():
            raise RouteError("configuration")
        result.append(os.path.normpath(value))
    return tuple(sorted(set(result)))
