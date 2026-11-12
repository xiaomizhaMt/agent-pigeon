"""Explicit preview/apply/remove for the single product-owned user-level Claude Stop hook."""

import json
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from agent_context_hub.domain.message_routes import RouteError

from .b_state import _write, code_location, installation
from .files import atomic_write, json_bytes
from .install_lock import InstallationLock
from .lifecycle_files import json_doc, raw_file, sha
from .paths import StoreLayout

RECORD = "b-claude-wake.json"
GUARD_TAG = "ach-b-claude-wake-guard/1"


def guard_code(import_root: Path) -> str:
    """Only an explicit return value 2 from our hook may become a native wake."""
    source = import_root / "agent_context_hub/interfaces/claude_wake_hook.py"
    return (
        "import contextlib, io, os, sys\n"
        "result = 0\n"
        "try:\n"
        "    output = io.TextIOWrapper(io.BytesIO(), encoding='utf-8')\n"
        "    errors = io.TextIOWrapper(io.BytesIO(), encoding='utf-8')\n"
        "    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):\n"
        f"        source = {json.dumps(str(source))}\n"
        "        if not os.path.isfile(source):\n"
        "            raise ImportError('wake_module_missing')\n"
        f"        sys.path.insert(0, {json.dumps(str(import_root))})\n"
        "        from agent_context_hub.interfaces import claude_wake_hook as hook\n"
        "        if not os.path.samefile(hook.__file__, source):\n"
        "            raise ImportError('wake_module_mismatch')\n"
        f"        value = hook.main(sys.argv[2:]) if sys.argv[1:2] == [{GUARD_TAG!r}] else 0\n"
        "        result = 2 if type(value) is int and value == 2 else 0\n"
        "    if result == 2:\n"
        "        errors.flush()\n"
        "        sys.stderr.buffer.write(errors.buffer.getvalue())\n"
        "        sys.stderr.flush()\n"
        "except BaseException:\n"
        "    result = 0\n"
        "raise SystemExit(result)\n"
    )


def hook_entry(prefix: list[str], layout: StoreLayout) -> dict[str, object]:
    root, _ = code_location()
    import_root = root / "src" if (root / "src/agent_context_hub").is_dir() else root.parent
    return {
        "hooks": [
            {
                "type": "command",
                "command": prefix[0],
                "args": [
                    "-B",
                    "-X",
                    "utf8",
                    "-c",
                    guard_code(import_root),
                    GUARD_TAG,
                    "--store",
                    str(layout.root),
                    "--config",
                    str(layout.child("config.json")),
                    "claude-wake-hook",
                ],
                "asyncRewake": True,
                "timeout": 1500,
            }
        ]
    }


def owns_candidate(value: object) -> bool:
    if not isinstance(value, dict) or not isinstance(value.get("hooks"), list):
        return False
    return any(
        isinstance(hook, dict)
        and isinstance(hook.get("args"), list)
        and (
            GUARD_TAG in hook["args"]
            # Reject collisions with a pre-release unguarded entry; never leave both installed.
            or "claude-wake-hook" in hook["args"]
        )
        for hook in value["hooks"]
    )


def transform(
    before: bytes | None,
    entry: dict[str, object],
    *,
    remove: bool = False,
    created_hooks: bool = False,
    created_stop: bool = False,
) -> bytes:
    doc = json_doc(before)
    if not remove and doc.get("disableAllHooks") is True:
        raise RouteError("claude_hooks_disabled")
    hooks = doc.get("hooks", {})
    if not isinstance(hooks, dict):
        raise RouteError("configuration")
    stops = hooks.get("Stop", [])
    if not isinstance(stops, list):
        raise RouteError("configuration")
    matches = [value for value in stops if owns_candidate(value)]
    if len(matches) > 1 or matches and matches[0] != entry:
        raise RouteError("owned_hook_changed")
    if remove:
        if not matches:
            return before if before is not None else b"{}\n"
        hooks["Stop"] = [value for value in stops if value != entry]
        if not hooks["Stop"] and created_stop:
            hooks.pop("Stop")
        if not hooks and created_hooks:
            doc.pop("hooks", None)
    else:
        if matches:
            return before or b"{}\n"
        hooks["Stop"] = [*stops, entry]
        doc["hooks"] = hooks
    return (json.dumps(doc, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


def stored(layout: StoreLayout) -> dict[str, Any]:
    return json_doc(raw_file(layout.child(RECORD)))


def settings_path(home: Path | None = None) -> Path:
    return (home or Path.home()) / ".claude/settings.json"


def plan(
    layout: StoreLayout,
    *,
    home: Path | None = None,
    prefix: list[str] | None = None,
) -> dict[str, Any]:
    if installation(layout).get("parts", {}).get("claude", {}).get("state") != "installed":
        raise RouteError("claude_mcp_not_installed")
    path, owner = settings_path(home), stored(layout)
    before = raw_file(path)
    entry = hook_entry(prefix or code_location()[1], layout)
    document = json_doc(before)
    after = transform(before, entry)
    existing = (
        [value for value in document.get("hooks", {}).get("Stop", []) if owns_candidate(value)]
        if isinstance(document.get("hooks", {}), dict)
        else []
    )
    if existing and (
        owner.get("entry") != entry or owner.get("state") not in ("planned", "failed", "installed")
    ):
        raise RouteError("unowned_hook_exists")
    result: dict[str, Any] = {
        "format": "ach.claude-wake-install/1",
        "state": "review_required",
        "store": str(layout.root),
        "path": str(path),
        "entry": entry,
        "before_sha256": sha(before) if before is not None else None,
        "after_sha256": sha(after),
        "created_hooks": "hooks" not in document,
        "created_stop": "Stop" not in document.get("hooks", {}),
        "max_hook_seconds": 1500,
        "changes": "Add one owned Stop hook; preserve other settings. No message or wake test.",
    }
    result["plan_sha256"] = sha(json_bytes(result))
    return result


def enable(layout: StoreLayout, expected: str, *, home: Path | None = None) -> dict[str, object]:
    layout.initialize()
    with InstallationLock(layout):
        owner = stored(layout)
        saved = owner.get("plan")
        value = (
            saved
            if (
                owner.get("state") in ("planned", "failed")
                and isinstance(saved, dict)
                and saved.get("plan_sha256") == expected
            )
            else plan(layout, home=home)
        )
        stable = {k: v for k, v in value.items() if k != "plan_sha256"}
        if value.get("plan_sha256") != expected or sha(json_bytes(stable)) != expected:
            raise RouteError("installation_plan_changed")
        path = settings_path(home)
        if value.get("path") != str(path) or value.get("store") != str(layout.root):
            raise RouteError("installation_plan_changed")
        before = raw_file(path)
        after = transform(before, value["entry"])
        if (
            owner.get("state") == "installed"
            and before == after
            and owner.get("entry") == value["entry"]
        ):
            return {"state": "already_installed", "path": str(path)}
        if sha(after) != value["after_sha256"] or (
            (sha(before) if before is not None else None) != value["before_sha256"]
            and not (
                owner.get("state") in ("planned", "failed")
                and before is not None
                and sha(before) == value["after_sha256"]
            )
        ):
            raise RouteError("installation_plan_changed")
        record = {
            "format": "ach.claude-wake-owner/1",
            "state": "planned",
            "path": str(path),
            "entry": value["entry"],
            "plan": value,
            "plan_sha256": expected,
            "created_hooks": value["created_hooks"],
            "created_stop": value["created_stop"],
        }
        atomic_write(layout, layout.child(RECORD), json_bytes(record))
        try:
            _write(layout, path, before, after, "claude-wake-install")
            record["state"] = "installed"
            atomic_write(layout, layout.child(RECORD), json_bytes(record))
        except Exception:
            record["state"] = "failed"
            atomic_write(layout, layout.child(RECORD), json_bytes(record))
            raise
    return {
        "state": "installed",
        "path": str(path),
        "sha256": sha(after),
        "plan_sha256": expected,
        "old_sessions_may_use_visible_fallback": True,
    }


def disable(
    layout: StoreLayout,
    *,
    home: Path | None = None,
    lock_held: bool = False,
) -> dict[str, object]:
    with nullcontext() if lock_held else InstallationLock(layout):
        owner = stored(layout)
        if not owner or owner.get("state") == "removed":
            return {"state": "not_installed"}
        path = settings_path(home)
        if owner.get("path") != str(path) or not isinstance(owner.get("entry"), dict):
            raise RouteError("hook_ownership_unverified")
        before = raw_file(path)
        after = transform(
            before,
            owner["entry"],
            remove=True,
            created_hooks=owner.get("created_hooks") is True,
            created_stop=owner.get("created_stop") is True,
        )
        if before is not None:
            _write(layout, path, before, after, "claude-wake-remove")
        owner["state"] = "removed"
        atomic_write(layout, layout.child(RECORD), json_bytes(owner))
        return {"state": "removed", "path": str(path), "other_hooks_preserved": True}


def available(layout: StoreLayout, *, home: Path | None = None) -> bool:
    try:
        owner = stored(layout)
        path = settings_path(home)
        if owner.get("state") != "installed" or owner.get("path") != str(path):
            return False
        entry = owner.get("entry")
        if not isinstance(entry, dict):
            return False
        raw = raw_file(path)
        doc = json_doc(raw)
        matches = [value for value in doc.get("hooks", {}).get("Stop", []) if owns_candidate(value)]
        return doc.get("disableAllHooks") is not True and matches == [entry]
    except Exception:
        return False


def status(layout: StoreLayout) -> dict[str, object]:
    owner = stored(layout)
    return {
        "state": owner.get("state", "not_installed"),
        "configured": available(layout),
        "path": owner.get("path", str(settings_path())),
    }
