"""Owned installation state and stable source entry, without copying the program."""

import os
import sys
from pathlib import Path
from typing import Any

from agent_context_hub.domain.message_routes import RouteError

from .files import atomic_write, json_bytes
from .lifecycle_files import compare_write, json_doc, raw_file, sha
from .paths import StoreLayout


def code_location() -> tuple[Path, list[str]]:
    here = Path(__file__).resolve()
    repository = here.parents[4]
    python = Path(sys.executable)
    if python.name.casefold() == "pythonw.exe":
        python = python.with_name("python.exe")
    prefix = [str(python), "-B", "-X", "utf8"]
    if (repository / "scripts/run_hub.py").is_file() and (
        repository / "src/agent_context_hub"
    ).is_dir():
        return repository, prefix + [str(repository / "scripts/run_hub.py")]
    return here.parents[2], prefix + ["-m", "agent_context_hub"]


def layout_for(store: Path | None) -> StoreLayout:
    root, _ = code_location()
    if store is None:
        default = Path.home() / ".agent-context-hub"
        configured = json_doc(raw_file(default / "config.json")).get("store", str(default))
        if not isinstance(configured, str):
            raise RouteError("configuration")
        store = Path(configured)
    return StoreLayout.resolve(store, application_root=root)


def installation(layout: StoreLayout) -> dict[str, Any]:
    path = layout.child("b-installation.json")
    if path.is_file():
        return json_doc(raw_file(path))
    return {"format": "ach.b.installation/1", "parts": {}, "projects": []}


def client_path(endpoint: str) -> Path:
    if endpoint == "codex":
        return Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))) / "config.toml"
    return Path.home() / ".claude.json"


def client_entry(prefix: list[str], layout: StoreLayout, endpoint: str) -> dict[str, object]:
    return {
        "command": prefix[0],
        "args": [
            *prefix[1:],
            "--store",
            str(layout.root),
            "--config",
            str(layout.child("config.json")),
            "mcp",
            "--messaging-endpoint",
            endpoint,
        ],
    }


def _save(layout: StoreLayout, state: dict[str, Any]) -> None:
    atomic_write(layout, layout.child("b-installation.json"), json_bytes(state))


def _write(layout: StoreLayout, path: Path, before: bytes | None, after: bytes, label: str) -> None:
    if before == after:
        return
    backup = layout.child(
        "backups", label + "-" + (sha(before) if before is not None else "absent") + ".bak"
    )
    compare_write(path, before, after, backup)
