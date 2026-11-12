"""Whitelist-only current-client identity lookup for a configured native hook."""

import stat
from collections.abc import Iterator
from pathlib import Path
from uuid import UUID

from agent_context_hub.adapters.projects import claude_project, windows_directory
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.inventory_types import TitleState
from agent_context_hub.domain.models import NativeIdentity, ProjectKey, SourceSession
from agent_context_hub.domain.native_hooks import CurrentClient, HookEvent

from .client_inventory import LocalInventory, title_value
from .client_projects import MAX_METADATA_BYTES, LocalClientProjects
from .runtime.files import finish_io
from .runtime.json_fields import JsonFields
from .runtime.native_paths import transcript_locator
from .sources import LocalSources


class LocalCurrentClients:
    def __init__(self, projects: LocalClientProjects, sources: LocalSources) -> None:
        self.projects, self.sources = projects, sources

    @staticmethod
    def _matching(sessions: Path, desktop_id: str) -> Iterator[Path]:
        # Glob/is_dir can suppress access errors. A hidden matching record must
        # not make the current desktop mapping look uniquely verified.
        try:
            mode = sessions.stat().st_mode
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(mode):
            raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED)
        for account in sessions.iterdir():
            if not LocalInventory._directory(account):
                continue
            for organization in account.iterdir():
                if not LocalInventory._directory(organization):
                    continue
                path = organization / (desktop_id + ".json")
                try:
                    mode = path.stat().st_mode
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(mode):
                    raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED)
                yield path

    def _claude(self, desktop_id: str) -> CurrentClient:
        try:
            if not desktop_id.startswith("local_"):
                raise ValueError("desktop")
            UUID(desktop_id[6:])
        except ValueError as exc:
            raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED) from exc
        if (
            self.projects.claude_desktop_ids is not None
            and desktop_id not in self.projects.claude_desktop_ids
        ):
            raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED)
        roots = self.projects._roots()
        matches = []
        seen: set[Path] = set()
        for root in roots:
            sessions = root / "claude-code-sessions"
            for path in self._matching(sessions, desktop_id):
                resolved = path.resolve()
                if resolved in seen:
                    continue
                if not resolved.is_relative_to(sessions.resolve()):
                    raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED)
                seen.add(resolved)
                data = self.projects._read(path)
                native_id = data.get("cliSessionId")
                if not isinstance(native_id, str) or data.get("sessionId") != desktop_id:
                    raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED)
                scratch = tuple(
                    p
                    for candidate in roots
                    if (
                        p := windows_directory(
                            str(
                                candidate
                                / "scratch-workspaces"
                                / path.parent.parent.name
                                / path.parent.name
                            )
                        )
                    )
                    is not None
                )
                project = claude_project(
                    data, desktop_id=desktop_id, session_id=native_id, scratch_roots=scratch
                )
                title, state = title_value(data.get("title"))
                matches.append(
                    CurrentClient(NativeIdentity("claude", native_id), project, title, state)
                )
        if len(matches) != 1:
            raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED)
        return matches[0]

    async def claude_desktop(self, desktop_id: str) -> CurrentClient:
        try:
            return await finish_io(lambda: self._claude(desktop_id))
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED) from exc

    def identify_metadata(self, endpoint: str, identity: str) -> CurrentClient:
        if endpoint == "claude":
            return self._claude(identity)
        if endpoint != "codex":
            raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED)
        native = NativeIdentity("codex", identity)
        project = self.projects._observe(native, ProjectKey("unknown"), None)
        try:
            title, state = self._codex_title(identity)
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED) from exc
        return CurrentClient(native, project, title, state)

    async def identify(self, endpoint: str, identity: str) -> CurrentClient:
        try:
            return await finish_io(lambda: self.identify_metadata(endpoint, identity))
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED) from exc

    def _codex_title(self, native_id: str) -> tuple[str | None, TitleState]:
        index = self.projects.codex_state.with_name("session_index.jsonl")
        with index.open("rb") as stream:
            raw = stream.read(MAX_METADATA_BYTES + 1)
        if len(raw) > MAX_METADATA_BYTES:
            raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED)
        value: object = None
        for line in raw.splitlines(keepends=True):
            if not line.endswith(b"\n"):
                raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED)
            data = JsonFields(line.decode("utf-8")).root
            if data.get("id") == native_id:
                value = data.get("thread_name")
        return title_value(value)

    def _locator(self, event: HookEvent) -> Path:
        path = self.sources._path(transcript_locator(event.transcript_path))
        roots = tuple(self.sources._path(root) for root in self.sources.roots)
        if path.suffix.lower() != ".jsonl" or not any(
            path == root if root.is_file() else path.is_relative_to(root) for root in roots
        ):
            raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED)
        if event.endpoint == "claude" and any(
            p in ("subagents", "tool-results") for p in path.parts
        ):
            raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED)
        return path

    def peek_metadata(self, event: HookEvent) -> CurrentClient:
        try:
            path = self._locator(event)
            identity = NativeIdentity(event.endpoint, event.session_id)
            if event.endpoint == "claude":
                if event.desktop_id is None or event.log_id != event.session_id:
                    raise HubError(ErrorCode.RUNTIME_IDENTITY_REQUIRED)
                current = self._claude(event.desktop_id)
                if current.identity != identity:
                    raise HubError(ErrorCode.RUNTIME_IDENTITY_CHANGED)
                source = SourceSession(
                    identity, ProjectKey("unknown"), current.title, str(path), event.endpoint
                )
                return CurrentClient(
                    current.identity, current.project, current.title, current.title_state, source
                )
            project = self.projects._observe(identity, ProjectKey("unknown"), None)
            title, state = self._codex_title(event.session_id)
            source = SourceSession(
                identity, ProjectKey("unknown"), title, str(path), event.endpoint
            )
            return CurrentClient(identity, project, title, state, source)
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED) from exc

    async def peek(self, event: HookEvent) -> CurrentClient:
        return await finish_io(lambda: self.peek_metadata(event))

    async def inspect(self, event: HookEvent) -> CurrentClient:
        current = await self.peek(event)
        assert current.source is not None
        source = await self.sources.probe(current.source.source_locator)
        if source.identity != current.identity:
            raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED)
        return CurrentClient(
            current.identity, current.project, current.title, current.title_state, source
        )
