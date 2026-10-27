"""Read client metadata without modifying clients or retaining unrelated field values."""

import stat
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from agent_context_hub.adapters.projects import (
    claude_project,
    codex_project,
    unknown,
    windows_directory,
)
from agent_context_hub.domain.errors import HubError
from agent_context_hub.domain.models import NativeIdentity, ProjectKey
from agent_context_hub.domain.projects import ClientProject

from .runtime.files import finish_io
from .runtime.json_fields import JsonField, JsonFields

MAX_METADATA_BYTES = 8 * 1024 * 1024
MAX_SESSION_FILES = 2000
_READS: ContextVar[dict[Path, JsonField | None] | None] = ContextVar("metadata_reads", default=None)


@contextmanager
def metadata_scope() -> Iterator[None]:
    """An operation sees one metadata snapshot; nothing survives into the next request."""
    if _READS.get() is not None:
        yield
        return
    token = _READS.set({})
    try:
        yield
    finally:
        _READS.reset(token)


class LocalClientProjects:
    def __init__(
        self,
        codex_state: Path | None = None,
        claude_roots: tuple[Path, ...] | None = None,
        claude_desktop_ids: tuple[str, ...] | None = None,
    ) -> None:
        self.codex_state = codex_state or Path.home() / ".codex" / ".codex-global-state.json"
        self.claude_roots = claude_roots
        self.claude_desktop_ids = claude_desktop_ids

    def _roots(self) -> tuple[Path, ...]:
        if self.claude_roots is not None:
            return self.claude_roots
        home = Path.home()
        roots = [home / "AppData/Roaming/Claude"]
        packages = home / "AppData/Local/Packages"
        try:
            mode = packages.stat().st_mode
        except FileNotFoundError:
            return tuple(roots)
        if not stat.S_ISDIR(mode):
            raise ValueError("metadata_inventory_unavailable")
        for path in packages.iterdir():
            if path.name.startswith("Claude_") and stat.S_ISDIR(path.stat().st_mode):
                roots.append(path / "LocalCache/Roaming/Claude")
        return tuple(roots)

    @staticmethod
    def _read(path: Path) -> JsonField:
        cache = _READS.get()
        if cache is not None and path in cache:
            cached = cache[path]
            if cached is None:
                raise ValueError("metadata_unavailable")
            return cached
        if cache is not None:
            cache[path] = None
        with path.open("rb") as stream:
            raw = stream.read(MAX_METADATA_BYTES + 1)
        if len(raw) > MAX_METADATA_BYTES:
            raise ValueError("metadata_limit")
        value = JsonFields(raw.decode("utf-8")).root
        if cache is not None:
            cache[path] = value
        return value

    def _claude(
        self, identity: NativeIdentity, workdir: ProjectKey, title: str | None
    ) -> ClientProject:
        roots = self._roots()
        matches: list[ClientProject] = []
        seen: set[Path] = set()
        count = 0
        for root in roots:
            sessions = root / "claude-code-sessions"
            if not sessions.is_dir():
                continue
            for path in sessions.glob("*/*/local_*.json"):
                if self.claude_desktop_ids is not None and path.stem not in self.claude_desktop_ids:
                    continue
                resolved = path.resolve()
                if resolved in seen:
                    continue
                seen.add(resolved)
                count += 1
                if count > MAX_SESSION_FILES or not resolved.is_relative_to(sessions.resolve()):
                    return unknown("metadata_inventory_unavailable")
                data = self._read(path)
                # Only the two identity values are decoded for nonmatching entries.
                if data.get("cliSessionId") != identity.session_id:
                    continue
                if data.get("sessionId") != path.stem:
                    return unknown("identity_metadata_conflict")
                account, organization = path.parent.parent.name, path.parent.name
                scratch_roots = tuple(
                    normalized
                    for candidate in roots
                    if (
                        normalized := windows_directory(
                            str(candidate / "scratch-workspaces" / account / organization)
                        )
                    )
                    is not None
                )
                matches.append(
                    claude_project(
                        data,
                        desktop_id=path.stem,
                        session_id=identity.session_id,
                        scratch_roots=scratch_roots,
                    )
                )
        if len(matches) != 1:
            return unknown("identity_metadata_ambiguous" if matches else "metadata_unavailable")
        return matches[0]

    def _observe(
        self, identity: NativeIdentity, workdir: ProjectKey, title: str | None
    ) -> ClientProject:
        try:
            if identity.endpoint == "codex":
                return codex_project(self._read(self.codex_state), identity.session_id)
            if identity.endpoint == "claude":
                return self._claude(identity, workdir, title)
            return unknown("nonlocal_source")
        except OSError, ValueError, TypeError, RecursionError, HubError:
            # Never emit paths, raw JSON, account/organization values or exception messages.
            return unknown("metadata_unavailable")

    async def observe(
        self, identity: NativeIdentity, workdir: ProjectKey, title: str | None
    ) -> ClientProject:
        return await finish_io(lambda: self._observe(identity, workdir, title))
