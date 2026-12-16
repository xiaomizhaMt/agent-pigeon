"""Owned service control and semantic uninstall; data and development material stay put."""

import json
import os
import time
from pathlib import Path
from typing import Any

from agent_context_hub.domain.endpoints import MANAGED_ENDPOINTS, MANAGED_PARTS
from agent_context_hub.domain.message_routes import RouteError

from .b_state import _save, _write, installation
from .client import call, connection
from .files import json_bytes
from .install_lock import InstallationLock
from .lifecycle_files import json_doc, raw_file
from .mcp_names import pending_entry_update, registered_name, registration_plan, rewrite
from .paths import StoreLayout
from .windows_service import WindowsTasks


def service_action(
    layout: StoreLayout, action: str, tasks: WindowsTasks | None = None
) -> dict[str, Any]:
    manager = tasks or WindowsTasks()
    state = installation(layout)
    owned = state.get("parts", {}).get("service", {})
    name = owned.get("task_name")
    if not name:
        raise RouteError("service_not_installed")
    task = manager.query(name)
    if (
        not task.get("exists")
        and action == "stop"
        and owned.get("state")
        in (
            "disabled",
            "removing",
            "remove_failed",
        )
    ):
        return {"state": "already_stopped", "task": name}
    if not task.get("exists") or task.get("sha256") != owned.get("task_sha256"):
        raise RouteError("owned_task_conflict")
    if action == "status":
        return {k: v for k, v in task.items() if k != "xml"}
    if action in ("stop", "restart"):
        if task.get("state") == 4:
            try:
                call(connection(layout), "/v1/shutdown", post=True, timeout=3)
            except Exception:
                pass
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                task = manager.query(name)
                if task.get("sha256") != owned.get("task_sha256"):
                    raise RouteError("owned_task_conflict")
                if task.get("state") != 4:
                    break
                time.sleep(0.2)
            if task.get("state") == 4:
                # Only this exact owned task; native in-flight permits remain unknown on restart.
                manager.change("stop", name, expected=owned["task_sha256"])
        if action == "stop":
            return {"state": "stopped", "task": name}
    if action in ("start", "restart"):
        task = manager.query(name)
        if task.get("state") != 4:
            manager.change("start", name, expected=owned["task_sha256"])
        return {"state": "start_requested", "task": name}
    raise RouteError("invalid_action")


def disable(
    layout: StoreLayout, project: Path, part: str, tasks: WindowsTasks | None = None
) -> dict[str, Any]:
    if part not in (*MANAGED_PARTS, "all"):
        raise RouteError("invalid_input")
    if not layout.root.exists():
        return {"state": "not_installed"}
    project_text = str(project.resolve())
    with InstallationLock(layout):
        state = installation(layout)
        parts = state.get("parts", {})
        known = set(state.get("projects", []))
        for value in parts.values():
            known.update(value.get("owned_projects", []))
            if value.get("project"):
                known.add(value["project"])
        if not any(os.path.normcase(p) == os.path.normcase(project_text) for p in known):
            return {"state": "not_installed", "project": project_text, "data_preserved": True}
        targets = (*MANAGED_ENDPOINTS, "service") if part == "all" else (part,)
        # Refuse before disabling qualification, stopping service or changing the journal.
        if any(pending_entry_update(parts.get(target, {})) for target in targets):
            raise RouteError("entry_update_resume_required")
        remaining = [
            p
            for p in state.get("projects", [])
            if os.path.normcase(p) != os.path.normcase(project_text)
        ]
        if not remaining:
            from .generation_lifecycle import disable_generation

            active_disabled = disable_generation(layout)
            path = layout.child("messaging-compatibility.json")
            before = raw_file(path)
            if before is not None and not active_disabled:
                doc = json_doc(before)
                doc["enabled"] = False
                _write(layout, path, before, json_bytes(doc), "qualification-disable")
            if (
                parts.get("service", {}).get("task_name")
                and parts["service"].get("state") != "disabled"
            ):
                service_action(layout, "stop", tasks)
        if not remaining and part in ("claude", "all"):
            from .claude_wake_install import disable as disable_wake

            disable_wake(layout, lock_held=True)
        for target in targets:
            owned = parts.get(target, {})
            if not owned or owned.get("state") == "disabled":
                continue
            original_owner = json.loads(json.dumps(owned))
            owned["state"] = "removing"
            _save(layout, state)
            try:
                if target == "service":
                    config_path = layout.child("config.json")
                    before = raw_file(config_path)
                    config = json_doc(before)
                    config["messaging_projects"] = [
                        p
                        for p in config.get("messaging_projects", [])
                        if os.path.normcase(p) != os.path.normcase(project_text)
                    ]
                    _write(layout, config_path, before, json_bytes(config), "project-disable")
                    if not remaining:
                        manager = tasks or WindowsTasks()
                        current = manager.query(owned["task_name"])
                        if current.get("exists"):
                            manager.change(
                                "delete", owned["task_name"], expected=owned["task_sha256"]
                            )
                    else:
                        service_action(layout, "restart", tasks)
                elif remaining and owned.get("scope", "user") == "user":
                    owned["state"] = "installed"
                    continue
                else:
                    resource = owned.get("resource", {})
                    path = Path(owned.get("path", resource.get("path", "")))
                    entry = owned.get("entry", resource.get("entry"))
                    if not entry:
                        raise RouteError("rollback_evidence_missing")
                    before = raw_file(path)
                    scope = owned.get("scope", resource.get("scope", "user"))
                    registration = registration_plan(
                        before,
                        target,
                        project_text,
                        scope,
                        str(path),
                        entry,
                        original_owner,
                        registered_name(original_owner, project_text, scope),
                        allow_missing=True,
                    )
                    after = rewrite(before, entry, registration, remove=True)
                    _write(layout, path, before, after, target + "-disable")
                    owned["owned_projects"] = [
                        p
                        for p in owned.get("owned_projects", [])
                        if os.path.normcase(p) != os.path.normcase(project_text)
                    ]
                    if scope == "local":
                        owned.get("server_names", {}).pop(project_text, None)
                keep = bool(remaining) and (
                    target == "service" or bool(owned.get("owned_projects"))
                )
                owned["state"] = "installed" if keep else "disabled"
            except Exception as error:
                owned.update(
                    state="remove_failed",
                    error=error.code if isinstance(error, RouteError) else type(error).__name__,
                )
                _save(layout, state)
                raise
        if part in ("service", "all"):
            state["projects"] = remaining
        _save(layout, state)
        return {
            "state": "disabled",
            "part": part,
            "data_preserved": True,
            "shared_service_preserved": bool(remaining),
        }
