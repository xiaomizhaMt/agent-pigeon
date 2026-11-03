"""Cheap file-set/identity gate; full hashes are required before publication."""

from pathlib import Path
from typing import Any

from agent_context_hub.domain.message_routes import RouteError

from .native_versions import code_files, file_digest, file_identity


def code_paths(root: Path) -> set[str]:
    package = root / "src/agent_context_hub"
    if not package.is_dir():
        package = root
    if not (package / "__init__.py").is_file():
        raise RouteError("code_changed")
    result = {
        str(p.absolute())
        for p in package.rglob("*")
        if p.is_file() and p.suffix in (".py", ".sql", ".js", ".html", ".css")
    }
    launcher = root / "scripts/run_hub.py"
    if launcher.is_file():
        result.add(str(launcher.absolute()))
    return result


def verify_code(value: dict[str, Any], *, full: bool = False) -> None:
    root = Path(value["code_root"])
    expected = value["code_files"]
    if not expected or code_paths(root) != set(expected):
        raise RouteError("code_changed")
    try:
        for name, identity in value["code_identities"].items():
            if name not in expected or file_identity(Path(name)) != identity:
                raise RouteError("code_changed")
        if set(value["code_identities"]) != set(expected):
            raise RouteError("code_changed")
        if full and code_files(root) != expected:
            raise RouteError("code_changed")
    except OSError, ValueError:
        raise RouteError("code_changed") from None


def verify_config(value: dict[str, Any], path: Path) -> None:
    try:
        current = file_digest(path) if path.exists() else None
        if current != value.get("config_sha256"):
            raise RouteError("configuration_changed")
    except OSError, ValueError:
        raise RouteError("configuration_changed") from None
