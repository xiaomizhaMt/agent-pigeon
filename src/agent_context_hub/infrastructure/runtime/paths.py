import os
from dataclasses import dataclass
from pathlib import Path

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.models import ProjectKey


def utf16_length(path: str) -> int:
    return len(path.encode("utf-16-le")) // 2


def normalized_project(path: str) -> ProjectKey:
    return ProjectKey(os.path.normcase(str(Path(path).expanduser().resolve())))


def package_cache_path(path: Path) -> bool:
    parts = [p.casefold() for p in path.parts]
    return any(
        parts[i] == "packages" and "localcache" in parts[i + 2 :] for i in range(len(parts) - 2)
    )


@dataclass(frozen=True)
class StoreLayout:
    root: Path
    max_units: int = 240

    @classmethod
    def resolve(cls, root: Path, *, application_root: Path) -> StoreLayout:
        resolved = root.expanduser().resolve()
        blocked = [
            application_root.resolve(),
            Path.home().joinpath(".codex").resolve(),
            Path.home().joinpath(".claude").resolve(),
        ]
        if (
            resolved == Path(resolved.anchor)
            or resolved.drive.startswith("\\\\")
            or package_cache_path(resolved)
            or any(resolved.is_relative_to(p) for p in blocked)
        ):
            raise HubError(ErrorCode.PATH_UNAVAILABLE)
        if any((parent / ".git").exists() for parent in (resolved, *resolved.parents)):
            raise HubError(ErrorCode.STORE_IN_GIT)
        layout = cls(resolved)
        # Account for the longest owned object name and temporary suffix before creating a store.
        layout.child("objects", "ff", "f" * 62)
        layout.child("tmp", "f" * 32 + ".tmp")
        layout.child("backups", "state-0000000000000000.sqlite")
        layout.child("pause-scope-" + "f" * 64 + ".json")
        return layout

    def child(self, *parts: str) -> Path:
        if any(not p or p in (".", "..") or any(c in p for c in "/\\:") for p in parts):
            raise HubError(ErrorCode.PATH_UNAVAILABLE)
        path = self.root.joinpath(*parts)
        if utf16_length(str(path)) > self.max_units:
            raise HubError(ErrorCode.PATH_TOO_LONG)
        resolved = path.resolve()
        if not resolved.is_relative_to(self.root) or package_cache_path(resolved):
            raise HubError(ErrorCode.PATH_UNAVAILABLE)
        return path

    def initialize(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        # Recheck after creation: a redirected root is not an acceptable shared store.
        if self.root.resolve() != self.root or package_cache_path(self.root.resolve()):
            raise HubError(ErrorCode.PATH_UNAVAILABLE)
        for name in ("objects", "manifests", "tmp", "backups", "logs", "drafts"):
            child = self.child(name)
            if child.is_symlink() or child.is_junction():
                raise HubError(ErrorCode.PATH_UNAVAILABLE)
            child.mkdir(exist_ok=True)
