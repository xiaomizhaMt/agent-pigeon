"""Explicit native-format qualification, distinct from installation consent."""

import json
from dataclasses import dataclass
from pathlib import Path

from agent_context_hub.domain.message_routes import RouteError


@dataclass(frozen=True)
class RouteProfiles:
    # Empty shipped defaults perform no native I/O. Qualification is release/test evidence,
    # not an enrollment or project-authorization step exposed to agents or the panel.
    codex_desktop_path: str | None = None
    codex_desktop_version: str | None = None
    codex_module_hashes: tuple[tuple[str, str], ...] = ()
    codex_qualified: bool = False
    claude_versions: tuple[tuple[str, str, str], ...] = ()
    claude_qualified: bool = False
    claude_desktop_path: str | None = None
    claude_cli_path: str | None = None
    compatibility_path: str | None = None
    compatibility_sha256: str | None = None


def verify_claude_profile(profile: RouteProfiles) -> None:
    from .windows_process import file_version

    if (
        not profile.claude_qualified
        or not profile.claude_versions
        or not profile.claude_desktop_path
        or not profile.claude_cli_path
    ):
        raise RouteError("native_route_unverified")
    cli, desktop = file_version(profile.claude_cli_path), file_version(profile.claude_desktop_path)
    if not any((a, b) == (cli, desktop) for _, a, b in profile.claude_versions):
        raise RouteError("native_route_unverified")


def load_profiles(path: Path | None) -> RouteProfiles:
    if path is None:
        return RouteProfiles()
    try:
        if any(p.is_symlink() or p.is_junction() for p in (path, *path.parents)):
            raise ValueError("path")
        raw = path.read_bytes()
        if len(raw) > 65536:
            raise ValueError("limit")
        from pydantic import TypeAdapter

        return TypeAdapter(RouteProfiles).validate_json(raw, strict=True, extra="forbid")
    except OSError, ValueError, TypeError, json.JSONDecodeError:
        raise RouteError("native_route_unverified") from None
