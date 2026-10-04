import json
from dataclasses import dataclass
from pathlib import Path

from agent_context_hub.domain.errors import ErrorCode, HubError

from .codec import integer, mapping, sequence, string


@dataclass(frozen=True)
class Settings:
    store: Path
    port: int = 0
    source_roots: tuple[str, ...] = ()
    codex_state: Path | None = None
    claude_metadata_roots: tuple[Path, ...] | None = None
    claude_desktop_ids: tuple[str, ...] | None = None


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
            if set(data) - {"format_version", "store", "port", "source_roots", "client_metadata"}:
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
        return Settings(chosen, chosen_port, roots, codex, claude, ids)
    except (OSError, ValueError, KeyError, TypeError, HubError) as exc:
        raise HubError(ErrorCode.CONFIGURATION) from exc
