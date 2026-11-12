import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from agent_context_hub.adapters.projects import windows_directory
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.models import ProjectKey
from agent_context_hub.domain.native_hooks import HookScope

from .values import integer, mapping, sequence, string


@dataclass(frozen=True)
class Settings:
    store: Path
    port: int = 0
    source_roots: tuple[str, ...] = ()
    codex_state: Path | None = None
    claude_metadata_roots: tuple[Path, ...] | None = None
    claude_desktop_ids: tuple[str, ...] | None = None
    native_scopes: tuple[HookScope, ...] = ()
    messaging_manifest: Path | None = None
    messaging_sha256: str | None = None
    messaging_projects: tuple[str, ...] = ()
    messaging_profiles: Path | None = None
    messaging_compatibility: Path | None = None

    def __post_init__(self) -> None:
        if any(
            not Path(p).is_absolute() or windows_directory(p) is None
            for p in self.messaging_projects
        ):
            raise HubError(ErrorCode.CONFIGURATION)
        if self.messaging_profiles is not None and not self.messaging_profiles.is_absolute():
            raise HubError(ErrorCode.CONFIGURATION)
        if (
            self.messaging_compatibility is not None
            and not self.messaging_compatibility.is_absolute()
        ):
            raise HubError(ErrorCode.CONFIGURATION)
        if (
            (self.messaging_manifest is None) != (self.messaging_sha256 is None)
            or self.messaging_manifest is not None
            and (not self.messaging_manifest.is_absolute() or bool(self.native_scopes))
        ):
            raise HubError(ErrorCode.CONFIGURATION)
        if self.claude_desktop_ids is not None and any(
            not scope.identities
            or scope.endpoint == "claude"
            and not set(scope.identities) <= set(self.claude_desktop_ids)
            for scope in self.native_scopes
        ):
            # Whole-project inventory cannot be proven through a test-only allowlist.
            raise HubError(ErrorCode.CONFIGURATION)


def legacy_configuration(settings: Settings) -> str:
    value = {
        "version": 1,
        "scopes": sorted(
            (s.scope_id, s.endpoint, str(s.project), sorted(s.identities))
            for s in settings.native_scopes
        ),
        "codex_state": str(settings.codex_state) if settings.codex_state is not None else None,
        "claude_roots": sorted(map(str, settings.claude_metadata_roots))
        if settings.claude_metadata_roots is not None
        else None,
        "claude_ids": sorted(settings.claude_desktop_ids)
        if settings.claude_desktop_ids is not None
        else None,
        "source_roots": sorted(settings.source_roots),
    }
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def load_settings(
    *,
    store: Path | None = None,
    port: int | None = None,
    config: Path | None = None,
    home: Path | None = None,
) -> Settings:
    user_home = home or Path.home()
    defaults = user_home / ".agent-context-hub" / "config.json"
    values: dict[str, object] = {"store": str(defaults.parent), "port": 0, "source_roots": []}
    paths = [defaults] + ([config] if config is not None and config != defaults else [])
    try:
        for path in paths:
            if not path.is_file():
                if path == config:
                    raise HubError(ErrorCode.CONFIGURATION)
                continue
            data = mapping(json.loads(path.read_text(encoding="utf-8")))
            if integer(data.get("format_version")) != 1:
                raise HubError(ErrorCode.CONFIGURATION)
            if set(data) - {
                "format_version",
                "store",
                "port",
                "source_roots",
                "client_metadata",
                "native_scopes",
                "messaging_acceptance",
                "messaging_projects",
                "messaging_profiles",
                "messaging_compatibility",
            }:
                raise HubError(ErrorCode.CONFIGURATION)
            values.update({k: v for k, v in data.items() if k != "format_version"})
        chosen = store if store is not None else Path(string(values["store"]))
        chosen_port = port if port is not None else integer(values["port"])
        if (
            not chosen.is_absolute()
            or type(chosen_port) is not int
            or not 0 <= chosen_port <= 65535
        ):
            raise HubError(ErrorCode.CONFIGURATION)
        roots = tuple(string(i) for i in sequence(values["source_roots"]))
        if any(not Path(root).is_absolute() for root in roots):
            raise HubError(ErrorCode.CONFIGURATION)
        metadata = mapping(values.get("client_metadata", {}))
        if set(metadata) - {"codex_state", "claude_roots", "claude_desktop_ids"}:
            raise HubError(ErrorCode.CONFIGURATION)
        codex = Path(string(metadata["codex_state"])) if "codex_state" in metadata else None
        claude = (
            tuple(Path(string(x)) for x in sequence(metadata["claude_roots"]))
            if "claude_roots" in metadata
            else None
        )
        ids = (
            tuple(string(x) for x in sequence(metadata["claude_desktop_ids"]))
            if "claude_desktop_ids" in metadata
            else None
        )
        if (
            (codex is not None and not codex.is_absolute())
            or (claude is not None and any(not p.is_absolute() for p in claude))
            or (
                ids is not None
                and any(
                    not x.startswith("local_") or len(x) > 512 or any(c in x for c in "/\\:\0")
                    for x in ids
                )
            )
        ):
            raise HubError(ErrorCode.CONFIGURATION)
        scopes = []
        for value in sequence(values.get("native_scopes", [])):
            scope = mapping(value)
            if set(scope) != {"scope_id", "endpoint", "project", "identities"}:
                raise HubError(ErrorCode.CONFIGURATION)
            project = string(scope["project"])
            if project != "client-projectless":
                if not project.startswith("client-folder:"):
                    raise HubError(ErrorCode.CONFIGURATION)
                directory = windows_directory(project.removeprefix("client-folder:"))
                if directory is None:
                    raise HubError(ErrorCode.CONFIGURATION)
                project = "client-folder:" + directory
            scopes.append(
                HookScope(
                    string(scope["scope_id"]),
                    string(scope["endpoint"]),
                    ProjectKey(project),
                    tuple(string(i) for i in sequence(scope["identities"])),
                )
            )
        if len({s.scope_id for s in scopes}) != len(scopes):
            raise HubError(ErrorCode.CONFIGURATION)
        acceptance = mapping(values.get("messaging_acceptance", {}))
        if acceptance and set(acceptance) != {"manifest", "sha256"}:
            raise HubError(ErrorCode.CONFIGURATION)
        manifest = Path(string(acceptance["manifest"])) if acceptance else None
        manifest_hash = string(acceptance["sha256"]) if acceptance else None
        return Settings(
            chosen,
            chosen_port,
            roots,
            codex,
            claude,
            ids,
            tuple(scopes),
            manifest,
            manifest_hash,
            tuple(string(x) for x in sequence(values.get("messaging_projects", []))),
            Path(string(values["messaging_profiles"]))
            if values.get("messaging_profiles")
            else None,
            Path(string(values["messaging_compatibility"]))
            if values.get("messaging_compatibility")
            else None,
        )
    except (OSError, ValueError, KeyError, TypeError, HubError) as exc:
        raise HubError(ErrorCode.CONFIGURATION) from exc
