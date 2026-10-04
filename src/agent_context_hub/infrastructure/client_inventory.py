"""Explicit metadata-only inventory; never infer completeness from selected archives."""

from pathlib import Path

from agent_context_hub.adapters.projects import claude_project, codex_project, windows_directory
from agent_context_hub.domain.errors import HubError
from agent_context_hub.domain.gating import TitleState
from agent_context_hub.domain.inventory import InventoryMember, InventoryRead
from agent_context_hub.domain.models import NativeIdentity

from .client_projects import (
    MAX_METADATA_BYTES,
    MAX_SESSION_FILES,
    LocalClientProjects,
    metadata_scope,
)
from .runtime.files import finish_io
from .runtime.json_fields import JsonFields


def title_value(value: object) -> tuple[str | None, TitleState]:
    if (
        not isinstance(value, str)
        or len(value) > 512
        or any(0xD800 <= ord(ch) <= 0xDFFF for ch in value)
    ):
        return None, TitleState.UNKNOWN
    return (value, TitleState.KNOWN) if value.strip() else (None, TitleState.UNNAMED)


class LocalInventory:
    def __init__(self, projects: LocalClientProjects) -> None:
        self.projects = projects
        self._observed: dict[Path, tuple[int, int, int]] = {}

    @staticmethod
    def _signature(path: Path) -> tuple[int, int, int]:
        stat = path.stat()
        return stat.st_ino, stat.st_size, stat.st_mtime_ns

    def _watch(self, path: Path) -> None:
        signature = self._signature(path)
        old = self._observed.setdefault(path, signature)
        if old != signature:
            raise ValueError("inventory_changed")

    def _codex(self) -> tuple[InventoryMember, ...]:
        self._watch(self.projects.codex_state)
        document = self.projects._read(self.projects.codex_state)
        assigned = document.child("thread-project-assignments")
        outside = document.child("projectless-thread-ids")
        projects = document.child("local-projects")
        if assigned is None or outside is None or projects is None:
            raise ValueError("codex_inventory_unknown")
        projects.keys(MAX_SESSION_FILES)
        identifiers = set(assigned.keys(MAX_SESSION_FILES))
        for child in outside.items(MAX_SESSION_FILES):
            value = child.value()
            if not isinstance(value, str):
                raise ValueError("codex_inventory_unknown")
            identifiers.add(value)
        if len(identifiers) > MAX_SESSION_FILES:
            raise ValueError("inventory_limit")
        title_index = self.projects.codex_state.with_name("session_index.jsonl")
        self._watch(title_index)
        with title_index.open("rb") as stream:
            raw = stream.read(MAX_METADATA_BYTES + 1)
        if len(raw) > MAX_METADATA_BYTES:
            raise ValueError("inventory_limit")
        titles: dict[str, object] = {}
        for line in raw.splitlines(keepends=True):
            if not line.endswith(b"\n"):
                raise ValueError("title_index_incomplete")
            entry = JsonFields(line.decode("utf-8")).root
            key = entry.get("id")
            if isinstance(key, str):
                identifiers.add(key)
                if len(identifiers) > MAX_SESSION_FILES:
                    raise ValueError("inventory_limit")
                titles[key] = entry.get("thread_name")
            else:
                raise ValueError("title_index_incomplete")
        members = []
        for key in sorted(identifiers):
            project = codex_project(document, key)
            if project.issue == "nonlocal_source":
                continue
            title, state = title_value(titles.get(key))
            members.append(InventoryMember(NativeIdentity("codex", key), title, state, project))
        return tuple(members)

    def _claude(self) -> tuple[InventoryMember, ...]:
        if self.projects.claude_desktop_ids is not None:
            # An E9/test allowlist is never evidence of the whole client's inventory.
            raise ValueError("scoped_inventory_is_not_complete")
        roots = self.projects._roots()
        seen: set[Path] = set()
        members = []
        bytes_read = 0
        found_root = False
        for root in roots:
            sessions = root / "claude-code-sessions"
            if not sessions.exists():
                continue
            found_root = True
            self._watch(sessions)
            # Explicit scandir-backed iteration: access errors cannot masquerade as empty results.
            for account in sessions.iterdir():
                if account.is_symlink() or account.is_junction():
                    raise ValueError("inventory_alias_unverified")
                if not account.is_dir():
                    continue
                self._watch(account)
                for organization in account.iterdir():
                    if organization.is_symlink() or organization.is_junction():
                        raise ValueError("inventory_alias_unverified")
                    if not organization.is_dir():
                        continue
                    self._watch(organization)
                    for path in organization.iterdir():
                        if not (path.name.startswith("local_") and path.suffix == ".json"):
                            continue
                        resolved = path.resolve()
                        if resolved in seen:
                            continue
                        if not resolved.is_relative_to(sessions.resolve()):
                            raise ValueError("inventory_alias_unverified")
                        seen.add(resolved)
                        self._watch(path)
                        if len(seen) > MAX_SESSION_FILES or bytes_read > 16 * 1024 * 1024:
                            raise ValueError("inventory_limit")
                        document = self.projects._read(path)
                        bytes_read += len(document.document.text.encode("utf-8"))
                        if bytes_read > 16 * 1024 * 1024:
                            raise ValueError("inventory_limit")
                        if document.get("isRemote") is True:
                            continue
                        if document.get("sessionId") != path.stem:
                            raise ValueError("identity_metadata_conflict")
                        native = document.get("cliSessionId")
                        if not isinstance(native, str):
                            raise ValueError("identity_metadata_unknown")
                        scratch = tuple(
                            p
                            for candidate in roots
                            if (
                                p := windows_directory(
                                    str(
                                        candidate
                                        / "scratch-workspaces"
                                        / account.name
                                        / organization.name
                                    )
                                )
                            )
                            is not None
                        )
                        project = claude_project(
                            document, desktop_id=path.stem, session_id=native, scratch_roots=scratch
                        )
                        title, state = title_value(document.get("title"))
                        members.append(
                            InventoryMember(NativeIdentity("claude", native), title, state, project)
                        )
        if not found_root:
            raise ValueError("claude_inventory_unknown")
        return tuple(members)

    def _read(self) -> InventoryRead:
        self._observed = {}
        members: list[InventoryMember] = []
        issues = []
        with metadata_scope():
            for endpoint, reader in (("codex", self._codex), ("claude", self._claude)):
                try:
                    members.extend(reader())
                except OSError, ValueError, TypeError, RecursionError, HubError:
                    issues.append(endpoint + "_inventory_unavailable")
        try:
            if any(self._signature(path) != previous for path, previous in self._observed.items()):
                issues.append("inventory_changed_during_read")
        except OSError:
            issues.append("inventory_changed_during_read")
        if len({m.identity for m in members}) != len(members):
            issues.append("duplicate_inventory_identity")
        if any(m.project.kind == "unknown" for m in members):
            issues.append("inventory_membership_unknown")
        if any(m.title_state == TitleState.UNKNOWN for m in members):
            issues.append("inventory_title_unknown")
        return InventoryRead(tuple(members), not issues, tuple(issues))

    async def inventory(self) -> InventoryRead:
        # Independent invocation state, including concurrent refresh requests.
        return await finish_io(LocalInventory(self.projects)._read)


class UnavailableInventory:
    async def inventory(self) -> InventoryRead:
        return InventoryRead((), False, ("inventory_not_configured",))
