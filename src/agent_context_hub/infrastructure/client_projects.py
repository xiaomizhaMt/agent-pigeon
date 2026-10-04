"""Read client metadata without modifying clients or retaining unrelated field values."""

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
        if packages.is_dir():
            roots.extend(p / "LocalCache/Roaming/Claude" for p in packages.glob("Claude_*"))
        return tuple(roots)

    @staticmethod
    def _read(path: Path) -> JsonField:
        with path.open("rb") as stream:
            raw = stream.read(MAX_METADATA_BYTES + 1)
        if len(raw) > MAX_METADATA_BYTES:
            raise ValueError("metadata_limit")
        return JsonFields(raw.decode("utf-8")).root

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
