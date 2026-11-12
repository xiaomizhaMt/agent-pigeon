"""Filesystem discovery is explicit; only selected sessions are continuously archived."""

import asyncio
import hashlib
import os
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from urllib.parse import unquote, urlsplit

from agent_context_hub.adapters.claude import ClaudeRecords
from agent_context_hub.adapters.codex import CodexRecords
from agent_context_hub.adapters.records import (
    MAX_RECORD_BYTES,
    obj,
    project_records,
    strict_json,
    text,
)
from agent_context_hub.application.core_ports import SourceReader
from agent_context_hub.domain.archive import Discovery, DiscoveryIssue, FileObservation, Projection
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.models import NativeIdentity, ProjectKey, SourceSession
from agent_context_hub.infrastructure.runtime.paths import normalized_project
from agent_context_hub.infrastructure.runtime.source_files import (
    observe_file,
    open_bounded,
    shared_read,
)


class LocalSources:
    def __init__(
        self,
        roots: tuple[str, ...] = (),
        *,
        home: Path | None = None,
        forbidden: Path | None = None,
    ) -> None:
        user_home = home or Path.home()
        self.roots = roots or (
            str(user_home / ".codex" / "sessions"),
            str(user_home / ".codex" / "archived_sessions"),
            str(user_home / ".claude" / "projects"),
        )
        self.forbidden = forbidden

    def _path(self, locator: str) -> Path:
        path = Path(locator).expanduser()
        if not path.is_absolute() or path.drive.startswith("\\\\"):
            raise HubError(ErrorCode.PATH_UNAVAILABLE)
        resolved = path.resolve()
        if resolved.drive.startswith("\\\\"):
            raise HubError(ErrorCode.PATH_UNAVAILABLE)
        if self.forbidden and resolved.is_relative_to(self.forbidden):
            raise HubError(ErrorCode.PATH_UNAVAILABLE)
        return resolved

    def source_key(self, source: SourceSession) -> str:
        identity = "\0".join(
            (
                source.identity.endpoint,
                source.identity.session_id,
                os.path.normcase(source.source_locator),
            )
        )
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()

    def _probe(self, locator: str) -> SourceSession:
        path = self._path(locator)
        session_id = None
        session_ids: list[str] = []
        cwd = None
        title = None
        agent_name = None
        source_format = None
        # Bounded line buffers; scan metadata without retaining message bodies.
        with shared_read(path) as stream:
            upper = os.fstat(stream.fileno()).st_size
            while stream.tell() < upper:
                raw = stream.readline(min(MAX_RECORD_BYTES + 1, upper - stream.tell()))
                if not raw:
                    break
                if len(raw) > MAX_RECORD_BYTES:
                    while raw and not raw.endswith(b"\n") and stream.tell() < upper:
                        raw = stream.readline(min(MAX_RECORD_BYTES + 1, upper - stream.tell()))
                    continue
                if not raw.endswith(b"\n"):
                    continue
                try:
                    value = strict_json(raw)
                except ValueError, RecursionError:
                    continue
                if value.get("type") == "session_meta":
                    payload = obj(value.get("payload"))
                    candidate = text(payload.get("id", payload.get("session_id")))
                    if candidate:
                        if source_format not in (None, "codex") or session_id not in (
                            None,
                            candidate,
                        ):
                            raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
                        session_id, source_format = candidate, "codex"
                        if candidate not in session_ids:
                            session_ids.append(candidate)
                        cwd = text(payload.get("cwd")) or cwd
                elif isinstance(value.get("sessionId"), str) and "type" in value:
                    candidate = text(value.get("sessionId"))
                    if source_format not in (None, "claude"):
                        raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
                    if not candidate:
                        continue
                    session_id, source_format = candidate, "claude"
                    if candidate not in session_ids:
                        session_ids.append(candidate)
                    cwd = text(value.get("cwd")) or cwd
                    if value.get("type") == "custom-title":
                        title = text(value.get("customTitle"))
                    if value.get("type") == "agent-name":
                        agent_name = text(value.get("agentName"))
        if not session_id or not source_format:
            raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
        if source_format == "codex":
            # Read only a nearby native index; never search the entire user profile.
            for parent in path.parents:
                if parent.name in ("sessions", "archived_sessions"):
                    title = self._codex_title(parent.parent / "session_index.jsonl", session_id)
                    break
        return SourceSession(
            NativeIdentity(source_format, session_id),
            normalized_project(cwd) if cwd and Path(cwd).is_absolute() else ProjectKey("unknown"),
            title or agent_name,
            str(path),
            source_format,
            tuple(session_ids),
        )

    @staticmethod
    def _codex_title(index: Path, session_id: str) -> str | None:
        title = None
        try:
            with shared_read(index) as stream:
                size = os.fstat(stream.fileno()).st_size
                while stream.tell() < size:
                    raw = stream.readline(min(MAX_RECORD_BYTES + 1, size - stream.tell()))
                    if not raw.endswith(b"\n") or len(raw) > MAX_RECORD_BYTES:
                        return None
                    value = strict_json(raw)
                    if value.get("id") == session_id:
                        title = text(value.get("thread_name"))
        except OSError, ValueError, RecursionError:
            return None
        return title or None

    async def probe(self, locator: str) -> SourceSession:
        try:
            return await asyncio.to_thread(self._probe, locator)
        except OSError as exc:
            raise HubError(ErrorCode.PATH_UNAVAILABLE) from exc

    async def list_sessions(self, roots: tuple[str, ...] = ()) -> Discovery:
        def discover() -> Discovery:
            sessions: dict[str, SourceSession] = {}
            issues: list[DiscoveryIssue] = []
            visited: set[Path] = set()
            for locator in roots or self.roots:
                try:
                    root = self._path(locator)
                    paths = [root] if root.is_file() else []
                    if root.is_dir():

                        def failed(error: OSError, scope: Path = root) -> None:
                            issues.append(
                                DiscoveryIssue(str(error.filename or scope), "path_unavailable")
                            )

                        for directory, dirs, files in os.walk(
                            root, followlinks=False, onerror=failed
                        ):
                            dirs[:] = sorted(
                                d
                                for d in dirs
                                if d not in ("tool-results", "subagents", ".git")
                                and not Path(directory, d).is_symlink()
                                and not Path(directory, d).is_junction()
                            )
                            paths.extend(
                                Path(directory, f) for f in sorted(files) if f.endswith(".jsonl")
                            )
                            if len(paths) > 1000:
                                issues.append(
                                    DiscoveryIssue(
                                        str(root), "discovery_limit_choose_narrower_root"
                                    )
                                )
                                paths = paths[:1000]
                                break
                    if not paths and not root.exists():
                        issues.append(DiscoveryIssue(str(root), "path_unavailable"))
                    for path in paths:
                        if path.resolve() in visited:
                            continue
                        visited.add(path.resolve())
                        try:
                            source = self._probe(str(path))
                            sessions[self.source_key(source)] = source
                        except (HubError, OSError) as exc:
                            issues.append(
                                DiscoveryIssue(
                                    str(path),
                                    exc.code.value
                                    if isinstance(exc, HubError)
                                    else "path_unavailable",
                                )
                            )
                except HubError as exc:
                    issues.append(DiscoveryIssue(locator, exc.code.value))
            return Discovery(tuple(sessions.values()), tuple(issues))

        return await asyncio.to_thread(discover)

    def open(self, locator: str) -> AbstractAsyncContextManager[SourceReader]:
        return open_bounded(str(self._path(locator)))

    async def observe(self, locator: str) -> FileObservation:
        return await observe_file(str(self._path(locator)))

    async def project(self, source: SourceSession, chunks: AsyncIterator[bytes]) -> Projection:
        if source.source_format == "codex":
            return await project_records(source, chunks, CodexRecords())
        if source.source_format == "claude":
            return await project_records(source, chunks, ClaudeRecords())
        raise HubError(ErrorCode.UNSUPPORTED_FORMAT)

    def dependency_path(
        self, source: SourceSession, locator: str, session_id: str | None = None
    ) -> str:
        if locator.startswith("file://"):
            url = urlsplit(locator)
            if url.netloc or url.query or url.fragment:
                raise HubError(ErrorCode.PATH_UNAVAILABLE)
            locator = unquote(url.path)
            if os.name == "nt" and len(locator) > 2 and locator[0] == "/" and locator[2] == ":":
                locator = locator[1:]
        path = self._path(locator)
        session_path = Path(source.source_locator)
        if source.source_format == "claude":
            observed = source.session_ids or (source.identity.session_id,)
            owner = session_id or (observed[0] if len(observed) == 1 else None)
            if (
                owner is None
                or owner not in observed
                or owner in (".", "..")
                or any(c in owner for c in "/\\:")
            ):
                raise HubError(ErrorCode.PATH_UNAVAILABLE)
            allowed = session_path.parent / owner / "tool-results"
            base = session_path.parent
        else:
            homes = [
                p.parent
                for p in session_path.parents
                if p.name in ("sessions", "archived_sessions")
            ]
            if not homes:
                raise HubError(ErrorCode.PATH_UNAVAILABLE)
            allowed = homes[0] / "attachments"
            base = homes[0]
        # resolve handles traversal/junction escape. No network fetch or generic paths in prose.
        if not allowed.resolve().is_relative_to(base) or not path.is_relative_to(allowed.resolve()):
            raise HubError(ErrorCode.PATH_UNAVAILABLE)
        return str(path)
