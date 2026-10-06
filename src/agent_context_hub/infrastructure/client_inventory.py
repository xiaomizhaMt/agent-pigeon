"""Metadata-only inventory with endpoint coverage, localized unknowns and one retry."""

import stat
import time
from dataclasses import replace
from pathlib import Path

from agent_context_hub.adapters.projects import (
    claude_project,
    codex_project,
    unknown,
    windows_directory,
)
from agent_context_hub.domain.errors import HubError
from agent_context_hub.domain.inventory_types import (
    HookScope,
    InventoryCoverage,
    InventoryMember,
    InventoryRead,
    TitleState,
)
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


def _identifier(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 512
        or any(0xD800 <= ord(ch) <= 0xDFFF for ch in value)
    ):
        raise ValueError("identity_metadata_unknown")
    return value


def unread_member(endpoint: str, actor: str, code: str) -> InventoryMember:
    return InventoryMember(
        NativeIdentity(endpoint, actor) if endpoint == "codex" else None,
        None,
        TitleState.UNKNOWN,
        unknown(code),
        endpoint,
        actor,
        code,
        False,
    )


def inventory_read(
    members: tuple[InventoryMember, ...],
    coverage: tuple[InventoryCoverage, ...],
    extra: tuple[str, ...] = (),
) -> InventoryRead:
    issues = list(extra)
    for c in coverage:
        if not c.complete or c.issues:
            issues.extend(c.issues or (c.endpoint + "_inventory_unavailable",))
    identities = [m.identity for m in members if m.identity is not None]
    actors = [(m.endpoint, m.actor) for m in members if m.actor is not None]
    if len(set(identities)) != len(identities) or len(set(actors)) != len(actors):
        issues.append("duplicate_inventory_identity")
    if any(m.identity is None or m.identity_issue or not m.fields_trusted for m in members):
        issues.append("inventory_identity_unknown")
    if any(m.project.kind == "unknown" for m in members):
        issues.append("inventory_membership_unknown")
    if any(m.title_state == TitleState.UNKNOWN for m in members):
        issues.append("inventory_title_unknown")
    return InventoryRead(members, not issues, tuple(dict.fromkeys(issues)), coverage, 2)


class LocalInventory:
    def __init__(self, projects: LocalClientProjects, scopes: tuple[HookScope, ...] = ()) -> None:
        self.projects, self.scopes = projects, scopes
        self._observed: dict[Path, tuple[tuple[int, int, int], str, str | None]] = {}
        self._absent: dict[Path, str] = {}
        self._deadline = float("inf")

    @staticmethod
    def _signature(path: Path) -> tuple[int, int, int]:
        stat = path.stat()
        return stat.st_ino, stat.st_size, stat.st_mtime_ns

    def _budget(self) -> None:
        if time.monotonic() >= self._deadline:
            raise TimeoutError("inventory_timeout")

    def _watch(self, path: Path, endpoint: str, actor: str | None = None) -> None:
        self._budget()
        signature = self._signature(path)
        old = self._observed.setdefault(path, (signature, endpoint, actor))
        if old[0] != signature:
            raise ValueError("inventory_changed")

    def _actors(self, endpoint: str) -> tuple[str, ...] | None:
        enabled = tuple(s for s in self.scopes if s.endpoint == endpoint)
        if not self.scopes or any(not s.identities for s in enabled):
            return None
        return tuple(sorted({i for s in enabled for i in s.identities}))

    def _codex(self, actors: tuple[str, ...] | None) -> tuple[tuple[InventoryMember, ...], bool]:
        document = None
        identifiers: set[str] = set()
        doc_ok = True
        try:
            self._watch(self.projects.codex_state, "codex")
            document = self.projects._read(self.projects.codex_state)
            assigned = document.child("thread-project-assignments")
            outside = document.child("projectless-thread-ids")
            projects = document.child("local-projects")
            if assigned is None or outside is None or projects is None:
                raise ValueError("codex_inventory_unknown")
            projects.keys(MAX_SESSION_FILES)
            identifiers.update(_identifier(key) for key in assigned.keys(MAX_SESSION_FILES))
            identifiers.update(
                _identifier(child.value()) for child in outside.items(MAX_SESSION_FILES)
            )
        except OSError, ValueError, TypeError, RecursionError, HubError:
            self._budget()
            doc_ok = False
        titles: dict[str, object] = {}
        titles_ok = True
        try:
            index = self.projects.codex_state.with_name("session_index.jsonl")
            self._watch(index, "codex")
            with index.open("rb") as stream:
                raw = stream.read(MAX_METADATA_BYTES + 1)
            if len(raw) > MAX_METADATA_BYTES:
                raise ValueError("inventory_limit")
            for line in raw.splitlines(keepends=True):
                self._budget()
                if not line.endswith(b"\n"):
                    raise ValueError("title_index_incomplete")
                entry = JsonFields(line.decode("utf-8")).root
                key = _identifier(entry.get("id"))
                identifiers.add(key)
                if len(identifiers) > MAX_SESSION_FILES:
                    raise ValueError("inventory_limit")
                titles[key] = entry.get("thread_name")
        except OSError, ValueError, TypeError, RecursionError, HubError:
            self._budget()
            titles_ok = False
            titles = {}  # An unreadable later entry may supersede any earlier title.
        if len(identifiers) > MAX_SESSION_FILES:
            raise ValueError("inventory_limit")
        members = []
        for key in actors if actors is not None else sorted(identifiers):
            self._budget()
            try:
                project = (
                    codex_project(document, key)
                    if document is not None
                    else unknown("metadata_unavailable")
                )
            except ValueError, TypeError, RecursionError, HubError:
                project = unknown("metadata_unavailable")
            if project.issue == "nonlocal_source":
                continue
            title, state = title_value(titles.get(key))
            members.append(InventoryMember(NativeIdentity("codex", key), title, state, project))
        return tuple(members), actors is not None or (doc_ok and titles_ok)

    def _claude_record(self, path: Path, roots: tuple[Path, ...]) -> InventoryMember | None:
        try:
            return self._read_claude_record(path, roots)
        except TimeoutError:
            raise
        except OSError, ValueError, TypeError, RecursionError, HubError:
            return unread_member("claude", path.stem, "inventory_record_unavailable")

    def _read_claude_record(self, path: Path, roots: tuple[Path, ...]) -> InventoryMember | None:
        actor = _identifier(path.stem)
        self._watch(path, "claude", actor)
        try:
            document = self.projects._read(path)
        except OSError, ValueError, TypeError, RecursionError, HubError:
            return unread_member("claude", actor, "inventory_record_unavailable")
        if document.get("sessionId") != actor:
            return unread_member("claude", actor, "identity_metadata_conflict")
        if document.get("isRemote") is True:
            return None
        title, state = title_value(document.get("title"))
        try:
            native = _identifier(document.get("cliSessionId"))
        except ValueError:
            return InventoryMember(
                None,
                title,
                state,
                unknown("identity_metadata_unknown"),
                "claude",
                actor,
                "identity_metadata_unknown",
            )
        account, organization = path.parent.parent.name, path.parent.name
        scratch = tuple(
            value
            for candidate in roots
            if (
                value := windows_directory(
                    str(candidate / "scratch-workspaces" / account / organization)
                )
            )
            is not None
        )
        try:
            project = claude_project(
                document, desktop_id=actor, session_id=native, scratch_roots=scratch
            )
        except ValueError, TypeError, RecursionError, HubError:
            project = unknown("metadata_unavailable")
        return InventoryMember(
            NativeIdentity("claude", native), title, state, project, actor_id=actor
        )

    def _roots(self) -> tuple[Path, ...]:
        if self.projects.claude_roots is not None:
            return self.projects.claude_roots
        home = Path.home()
        roots = [home / "AppData/Roaming/Claude"]
        packages = home / "AppData/Local/Packages"
        try:
            mode = packages.stat().st_mode
        except FileNotFoundError:
            self._absent[packages] = "claude"
            return tuple(roots)
        if not stat.S_ISDIR(mode):
            raise ValueError("inventory_alias_unverified")
        self._watch(packages, "claude")
        for package in packages.iterdir():
            self._budget()
            if package.name.startswith("Claude_") and stat.S_ISDIR(package.stat().st_mode):
                roots.append(package / "LocalCache/Roaming/Claude")
        return tuple(roots)

    @staticmethod
    def _directory(path: Path) -> bool:
        value = path.lstat()
        if stat.S_ISLNK(value.st_mode) or (
            getattr(value, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 1024)
        ):
            raise ValueError("inventory_alias_unverified")
        return stat.S_ISDIR(value.st_mode)

    def _claude(self, actors: tuple[str, ...] | None) -> tuple[tuple[InventoryMember, ...], bool]:
        if self.projects.claude_desktop_ids is not None and (
            actors is None or not set(actors).issubset(self.projects.claude_desktop_ids)
        ):
            raise ValueError("scoped_inventory_is_not_complete")
        roots = self._roots()
        seen: set[Path] = set()
        members: list[InventoryMember] = []
        found: set[str] = set()
        bytes_read = 0
        found_root = False
        for root in roots:
            self._budget()
            sessions = root / "claude-code-sessions"
            try:
                mode = sessions.stat().st_mode
            except FileNotFoundError:
                self._absent[sessions] = "claude"
                continue
            if not stat.S_ISDIR(mode):
                raise ValueError("inventory_alias_unverified")
            found_root = True
            self._watch(sessions, "claude")
            for account in sessions.iterdir():
                self._budget()
                if not self._directory(account):
                    continue
                self._watch(account, "claude")
                for organization in account.iterdir():
                    self._budget()
                    if not self._directory(organization):
                        continue
                    self._watch(organization, "claude")
                    for path in organization.iterdir():
                        self._budget()
                        if not (path.name.startswith("local_") and path.suffix == ".json"):
                            continue
                        if actors is not None and path.stem not in actors:
                            continue
                        resolved = path.resolve()
                        if resolved in seen:
                            continue
                        if not resolved.is_relative_to(sessions.resolve()):
                            raise ValueError("inventory_alias_unverified")
                        seen.add(resolved)
                        if len(seen) > MAX_SESSION_FILES:
                            raise ValueError("inventory_limit")
                        value = self._claude_record(path, roots)
                        watched = self._observed.get(path)
                        bytes_read += min(watched[0][1], MAX_METADATA_BYTES + 1) if watched else 0
                        if bytes_read > 16 * 1024 * 1024:
                            raise ValueError("inventory_limit")
                        found.add(path.stem)
                        if value is not None:
                            members.append(value)
        if actors is not None:
            members.extend(
                unread_member("claude", actor, "inventory_record_missing")
                for actor in actors
                if actor not in found
            )
        return tuple(members), actors is not None or found_root

    def _attempt(self) -> InventoryRead:
        self._observed = {}
        self._absent = {}
        members: list[InventoryMember] = []
        coverage = []
        with metadata_scope():
            for endpoint, reader in (("codex", self._codex), ("claude", self._claude)):
                actors = self._actors(endpoint)
                if actors == ():
                    continue
                try:
                    self._budget()
                    records, complete = reader(actors)
                    members.extend(records)
                    issues = () if complete else (endpoint + "_inventory_unavailable",)
                except TimeoutError:
                    complete, issues = False, ("inventory_timeout",)
                except OSError, ValueError, TypeError, RecursionError, HubError:
                    complete, issues = False, (endpoint + "_inventory_unavailable",)
                coverage.append(InventoryCoverage(endpoint, actors or (), complete, issues))
        changed: set[tuple[str, str | None]] = set()
        for path, endpoint in self._absent.items():
            try:
                self._budget()
                path.stat()
                changed.add((endpoint, None))
            except FileNotFoundError:
                pass
            except TimeoutError:
                coverage = [
                    replace(c, complete=False, issues=("inventory_timeout",)) for c in coverage
                ]
                break
            except OSError:
                changed.add((endpoint, None))
        for path, (previous, endpoint, actor) in self._observed.items():
            try:
                self._budget()
                if self._signature(path) != previous:
                    changed.add((endpoint, actor))
            except TimeoutError:
                coverage = [
                    replace(c, complete=False, issues=("inventory_timeout",)) for c in coverage
                ]
                break
            except OSError:
                changed.add((endpoint, actor))
        if changed:
            for endpoint, actor in changed:
                if actor is None:
                    coverage = [
                        replace(c, complete=False, issues=(endpoint + "_inventory_unavailable",))
                        if c.endpoint == endpoint
                        else c
                        for c in coverage
                    ]
                    members = [m for m in members if m.endpoint != endpoint]
                else:
                    members = [
                        unread_member(endpoint, actor, "inventory_record_changed")
                        if m.endpoint == endpoint and m.actor == actor
                        else m
                        for m in members
                    ]
        return inventory_read(
            tuple(members), tuple(coverage), ("inventory_changed_during_read",) if changed else ()
        )

    def _read(self, timeout: float = 1.0) -> InventoryRead:
        self._deadline = time.monotonic() + timeout
        result = self._attempt()
        if "inventory_changed_during_read" in result.issues and time.monotonic() < self._deadline:
            result = self._attempt()
        return result

    async def inventory(self, timeout: float = 1.0) -> InventoryRead:
        return await finish_io(lambda: LocalInventory(self.projects, self.scopes)._read(timeout))


class UnavailableInventory:
    async def inventory(self, timeout: float = 1.0) -> InventoryRead:
        return InventoryRead((), False, ("inventory_not_configured",))
