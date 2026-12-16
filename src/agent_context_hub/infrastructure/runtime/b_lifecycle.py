"""Portable Agent Pigeon setup plans. Mutations are explicit and only touch owned resources."""

import os
from pathlib import Path
from typing import Any, cast

from agent_context_hub.domain.endpoints import MANAGED_ENDPOINTS, MANAGED_PARTS
from agent_context_hub.domain.message_routes import RouteError

from .b_state import (
    _save as _save,
)
from .b_state import (
    _write as _write,
)
from .b_state import (
    client_entry as client_entry,
)
from .b_state import (
    client_path as client_path,
)
from .b_state import (
    code_location as code_location,
)
from .b_state import codex_cwd_mode
from .b_state import (
    installation as installation,
)
from .b_state import (
    layout_for as layout_for,
)
from .compatibility import read_document
from .files import json_bytes
from .lifecycle_files import (
    NAME,
    SERVER_NAMES,
    json_doc,
    raw_file,
    sha,
)
from .mcp_names import (
    archive_plan,
    local_names,
    pending_entry_update,
    pending_plan,
    registered_projects,
    registration_plan,
    registration_status,
    rewrite,
    write_name_record,
)
from .mcp_names import (
    plan_fingerprint as plan_fingerprint,
)
from .native_versions import (
    code_files,
    codex_modules,
    file_digest,
    inspect_binaries,
    installed_desktops,
)
from .paths import StoreLayout
from .windows_service import WindowsTasks, same_task, service_xml, task_name, user_sid


def discover(layout: StoreLayout) -> dict[str, Any]:
    root, prefix = code_location()
    binaries = inspect_binaries()
    packages = installed_desktops()
    for role, package in (("codex_desktop", "OpenAI.Codex"), ("claude_desktop", "Claude")):
        if not Path(str(binaries[role]["path"])).is_relative_to(Path(packages[package]["path"])):
            raise RouteError("installed_and_running_version_differ")
    modules = codex_modules(str(binaries["codex_desktop"]["path"]))
    cli = Path(str(binaries["claude_cli"]["path"]))
    parts = list(cli.parts)
    if "claude-code" not in parts:
        raise RouteError("claude_metadata_root_unverified")
    metadata = str(Path(*parts[: parts.index("claude-code")]))
    versions = str(binaries["claude_cli"]["version"]).split(".")
    if len(versions) != 4:
        raise RouteError("claude_version_unverified")
    profile = {
        "codex_desktop_path": binaries["codex_desktop"]["path"],
        "codex_desktop_version": binaries["codex_desktop"]["version"],
        "codex_module_hashes": modules,
        "codex_qualified": False,
        "claude_versions": [
            [
                binaries["claude_cli"]["registry_version"],
                binaries["claude_cli"]["version"],
                binaries["claude_desktop"]["version"],
            ]
        ],
        "claude_qualified": False,
        "claude_desktop_path": binaries["claude_desktop"]["path"],
        "claude_cli_path": binaries["claude_cli"]["path"],
    }
    return {
        "code_root": str(root),
        "prefix": prefix,
        "binaries": binaries,
        "installed_desktops": packages,
        "code_files": code_files(root),
        "profile": profile,
        "claude_metadata_root": metadata,
        "resources": {
            str(Path(str(binaries[role]["path"])).parent / "resources/app.asar"): file_digest(
                Path(str(binaries[role]["path"])).parent / "resources/app.asar"
            )
            for role in ("codex_desktop", "claude_desktop")
        },
    }


def service_config(layout: StoreLayout, project: str, facts: dict[str, Any]) -> dict[str, Any]:
    data = json_doc(raw_file(layout.child("config.json")))
    if data and data.get("format_version") != 1:
        raise RouteError("configuration")
    if data.get("messaging_acceptance"):
        raise RouteError("legacy_acceptance_configured")
    if data.get("store", str(layout.root)) != str(layout.root):
        raise RouteError("store_configuration_conflict")
    for key, filename in (
        ("messaging_profiles", "messaging-profile.json"),
        ("messaging_compatibility", "messaging-compatibility.json"),
    ):
        if data.get(key) not in (None, str(layout.child(filename))):
            raise RouteError("owned_resource_conflict")
        data[key] = str(layout.child(filename))
    data.update(format_version=1, store=str(layout.root))
    data.setdefault("port", 0)
    data.setdefault("source_roots", [])
    data.setdefault("native_scopes", [])
    data.setdefault("messaging_acceptance", {})
    projects = data.setdefault("messaging_projects", [])
    if not isinstance(projects, list):
        raise RouteError("configuration")
    if not any(os.path.normcase(str(p)) == os.path.normcase(project) for p in projects):
        projects.append(project)
    meta = data.setdefault("client_metadata", {})
    meta.setdefault("codex_state", str(client_path("codex").parent / ".codex-global-state.json"))
    meta.setdefault("claude_roots", [facts["claude_metadata_root"]])
    if meta.get("claude_desktop_ids") is not None:
        raise RouteError("test_scope_still_configured")
    return data


def plan(
    layout: StoreLayout,
    project: Path,
    part: str,
    scope: str = "user",
    *,
    facts: dict[str, Any] | None = None,
    tasks: WindowsTasks | None = None,
    sid: str | None = None,
    notifications: bool = True,
    server_name: str | None = None,
    codex_cwd: str | None = None,
) -> dict[str, Any]:
    project = project.resolve()
    if not project.is_dir() or part not in MANAGED_PARTS:
        raise RouteError("invalid_input")
    if server_name is not None and (part == "service" or server_name not in SERVER_NAMES):
        raise RouteError("invalid_server_name")
    cwd_mode = codex_cwd_mode(part, codex_cwd)
    facts = facts if facts is not None else discover(layout)
    current = installation(layout)
    resource: dict[str, Any]
    if part == "service":
        task = (tasks or WindowsTasks()).query(task_name(layout.root))
        owned = current.get("parts", {}).get("service", {})
        if task.get("exists") and task.get("sha256") != owned.get("task_sha256"):
            planned = owned.get("resource", {}).get("task_xml")
            if (
                not planned
                or owned.get("state") not in ("planned", "failed")
                or not same_task(task["xml"], planned)
            ):
                raise RouteError("owned_task_conflict")
        if not owned and any(
            layout.child(n).exists()
            for n in ("messaging-profile.json", "messaging-compatibility.json")
        ):
            raise RouteError("unowned_qualification_exists")
        before = raw_file(layout.child("config.json"))
        resource = {
            "path": str(layout.child("config.json")),
            "before_sha256": sha(before) if before is not None else None,
            "config": service_config(layout, str(project), facts),
            "task_name": task_name(layout.root),
            "task_before_sha256": task.get("sha256"),
            "task_xml": service_xml(layout.root, facts["prefix"], sid or user_sid()),
            "profile": facts["profile"],
        }
    else:
        path = client_path(part)
        before = raw_file(path)
        entry = client_entry(
            facts["prefix"], layout, part, code_root=facts["code_root"], codex_cwd=codex_cwd
        )
        owned = current.get("parts", {}).get(part, {})
        if pending_entry_update(owned):
            raise RouteError("entry_update_resume_required")
        target = server_name or NAME
        registration = registration_plan(
            before,
            part,
            str(project),
            scope,
            str(path),
            entry,
            owned,
            target,
        )
        previous_entry = owned.get("entry") if "previous_entry_sha256" in registration else None
        after = rewrite(before, entry, registration, previous_entry=previous_entry)
        resource = {
            "path": str(path),
            "entry": entry,
            "scope": scope,
            "server_name": target,
            "registration": registration,
            "before_sha256": sha(before) if before is not None else None,
            "after_sha256": sha(after),
        }
        if part == "codex":
            resource["codex_cwd"] = cwd_mode
        if previous_entry is not None:
            resource.update(
                previous_entry=previous_entry,
                previous_entry_sha256=registration["previous_entry_sha256"],
                entry_sha256=registration["entry_sha256"],
            )
    result = {
        "format": "ach.b.lifecycle/1",
        "action": "plan",
        "state": "review_required",
        "project": str(project),
        "store": str(layout.root),
        "part": part,
        "code_root": facts["code_root"],
        "prefix": facts["prefix"],
        "facts": facts,
        "resource": resource,
        "notifications": notifications,
        "outside_repo_creations": [
            str(layout.child(n))
            for n in ("objects", "manifests", "tmp", "backups", "logs", "drafts")
            if not layout.child(n).exists()
        ],
    }
    # Native clients update unrelated usage fields frequently. The approval fingerprint
    # binds our own entry; the actual write still uses a fresh whole-file exclusive CAS.
    result["plan_sha256"] = plan_fingerprint(result)
    return result


def resume_or_plan(
    layout: StoreLayout,
    project: Path,
    part: str,
    scope: str,
    expected: str,
    *,
    notifications: bool = True,
    server_name: str | None = None,
    codex_cwd: str | None = None,
) -> dict[str, Any]:
    if server_name is not None and (part == "service" or server_name not in SERVER_NAMES):
        raise RouteError("invalid_server_name")
    cwd_mode = codex_cwd_mode(part, codex_cwd)
    old = installation(layout).get("parts", {}).get(part, {})
    saved = old.get("plan")
    if saved and old.get("plan_sha256") == expected and old.get("state") in ("planned", "failed"):
        if saved["project"] != str(project.resolve()) or saved["facts"] != discover(layout):
            raise RouteError("installation_plan_changed")
        if part != "service" and saved["resource"]["scope"] != scope:
            raise RouteError("installation_plan_changed")
        if part != "service" and saved["resource"].get("server_name") != (server_name or NAME):
            raise RouteError("installation_plan_changed")
        if (
            part == "codex"
            and saved["resource"].get(
                "codex_cwd", "code-root" if "cwd" in saved["resource"]["entry"] else "none"
            )
            != cwd_mode
        ):
            raise RouteError("installation_plan_changed")
        if saved.get("notifications", True) != notifications:
            raise RouteError("installation_plan_changed")
        return cast(dict[str, Any], saved)
    return plan(
        layout,
        project,
        part,
        scope,
        notifications=notifications,
        server_name=server_name,
        codex_cwd=codex_cwd,
    )


def resume_from_file(layout: StoreLayout, path: Path, expected: str) -> dict[str, Any]:
    """Reuse only the reviewed options. Never install entries supplied by a file."""
    try:
        saved = json_doc(raw_file(path.resolve()))
        part, resource = saved["part"], saved["resource"]
        if (
            saved.get("format") != "ach.b.lifecycle/1"
            or saved.get("action") != "plan"
            or saved.get("store") != str(layout.root)
            or part not in MANAGED_PARTS
            or not isinstance(resource, dict)
            or type(saved.get("notifications")) is not bool
            or not isinstance(saved.get("project"), str)
            or not Path(saved["project"]).is_absolute()
            or saved.get("plan_sha256") != expected
            or plan_fingerprint(saved) != expected
        ):
            raise RouteError("installation_plan_changed")
        scope = resource.get("scope", "user")
        if scope not in ("user", "local"):
            raise RouteError("invalid_input")
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise RouteError("installation_plan_changed") from error
    current = resume_or_plan(
        layout, Path(saved["project"]), part, scope, expected,
        notifications=saved["notifications"], server_name=resource.get("server_name"),
        codex_cwd=resource.get("codex_cwd"),
    )
    if current.get("plan_sha256") != expected or plan_fingerprint(current) != expected:
        raise RouteError("installation_plan_changed")
    return current


def apply_plan(
    layout: StoreLayout, value: dict[str, Any], expected: str, *, tasks: WindowsTasks | None = None
) -> dict[str, Any]:
    if value.get("plan_sha256") != expected or plan_fingerprint(value) != expected:
        raise RouteError("installation_plan_changed")
    part = value["part"]
    if part not in MANAGED_PARTS or value.get("store") != str(layout.root):
        raise RouteError("installation_plan_changed")
    # Do not scan the store. Only standard initialization and named product files are used.
    layout.initialize()
    from .install_lock import InstallationLock

    with InstallationLock(layout):
        state = installation(layout)
        previous = state.setdefault("parts", {}).get(part, {})
        resource = value["resource"]
        client_before: bytes | None = None
        client_after = b""
        if part != "service":
            client_before = raw_file(Path(resource["path"]))
            observed = registration_plan(
                client_before,
                part,
                value["project"],
                resource["scope"],
                resource["path"],
                resource["entry"],
                previous,
                resource["server_name"],
            )
            same = observed == resource.get("registration")
            completed = (
                previous.get("state") == "installed"
                and observed["action"] == "already_installed"
                and value["project"] in state.get("projects", [])
                and (same or previous.get("plan_sha256") == expected)
            )
            if completed:
                return {
                    "state": "already_installed",
                    "part": part,
                    "server_name": resource["server_name"],
                }
            saved = pending_plan(
                previous,
                part,
                value["project"],
                resource["scope"],
                resource["path"],
                resource["entry"],
            )
            if not same and (saved is None or saved.get("plan_sha256") != expected):
                raise RouteError("owned_entry_changed")
            # Validate before journaling: a new plan cannot claim a concurrent same-value key.
            client_after = rewrite(
                client_before,
                resource["entry"],
                observed,
                previous_entry=resource.get("previous_entry"),
            )
        if previous.get("state") == "installed" and value["project"] in state.get("projects", []):
            if part == "service" and raw_file(Path(resource["path"])) == json_bytes(
                resource["config"]
            ):
                task = (tasks or WindowsTasks()).query(resource["task_name"])
                if task.get("sha256") != previous.get("task_sha256"):
                    raise RouteError("owned_task_conflict")
                if same_task(task["xml"], resource["task_xml"]):
                    return {"state": "already_installed", "part": part}
        if isinstance(previous.get("plan"), dict):
            archive_plan(layout, previous["plan"])
        archive_plan(layout, value)
        state["parts"][part] = {
            **previous,
            "state": "planned",
            "plan_sha256": expected,
            "project": value["project"],
            "resource": value["resource"],
            "plan": value,
        }
        if part != "service":
            state["parts"][part].update(
                server_name=resource["registration"]["source_name"] or resource["server_name"],
                registration_stage="planned",
                owned_projects=registered_projects(previous),
            )
            if resource["scope"] == "local":
                state["parts"][part]["server_names"] = local_names(previous)
        _save(layout, state)
        resource = value["resource"]
        try:
            if part == "service":
                config_path = Path(resource["path"])
                before = raw_file(config_path)
                desired = json_bytes(resource["config"])
                if (
                    before != desired
                    and (sha(before) if before is not None else None) != resource["before_sha256"]
                ):
                    raise RouteError("configuration_changed_after_plan")
                _write(
                    layout, config_path, before, json_bytes(resource["config"]), "service-config"
                )
                profile_path = layout.child("messaging-profile.json")
                compatibility = layout.child("messaging-compatibility.json")
                if not profile_path.exists():
                    _write(layout, profile_path, None, json_bytes(resource["profile"]), "profile")
                if not compatibility.exists():
                    _write(
                        layout,
                        compatibility,
                        None,
                        json_bytes(
                            {
                                "format": "ach.native.compatibility/1",
                                "enabled": False,
                                "binaries": value["facts"]["binaries"],
                                "code_files": value["facts"]["code_files"],
                                "resources": value["facts"].get("resources", {}),
                                "installed_desktops": value["facts"].get("installed_desktops", {}),
                                "profile_sha256": file_digest(profile_path),
                                "scheduler_required": True,
                            }
                        ),
                        "compatibility",
                    )
                manager = tasks or WindowsTasks()
                task = manager.query(resource["task_name"])
                if task.get("exists"):
                    if task.get("sha256") != resource["task_before_sha256"] and not same_task(
                        task["xml"], resource["task_xml"]
                    ):
                        raise RouteError("owned_task_conflict")
                    if not same_task(task["xml"], resource["task_xml"]):
                        from .b_maintenance import service_action

                        service_action(layout, "stop", manager)
                        manager.change(
                            "replace",
                            resource["task_name"],
                            xml=resource["task_xml"],
                            expected=task["sha256"],
                        )
                        task = manager.query(resource["task_name"])
                else:
                    manager.change("register", resource["task_name"], xml=resource["task_xml"])
                    task = manager.query(resource["task_name"])
                state["parts"][part].update(
                    task_name=resource["task_name"], task_sha256=task["sha256"]
                )
                # Journal ownership before starting; a failed start can be recovered/disabled.
                _save(layout, state)
                if task.get("state") == 4 and before != desired:
                    from .b_maintenance import service_action

                    service_action(layout, "restart", manager)
                elif task.get("state") != 4:
                    manager.change("start", resource["task_name"], expected=task["sha256"])
            else:
                path = Path(resource["path"])
                _write(layout, path, client_before, client_after, part + "-install")
                state["parts"][part]["registration_stage"] = "configuration_written"
                _save(layout, state)
                state["parts"][part].update(
                    entry=resource["entry"], scope=resource["scope"], path=str(path)
                )
                state["parts"][part]["owned_projects"] = sorted(
                    set(registered_projects(previous) + [value["project"]])
                )
                write_name_record(
                    state["parts"][part],
                    previous,
                    value["project"],
                    resource["scope"],
                    resource["server_name"],
                )
            state["parts"][part]["state"] = "installed"
            state["code_root"] = value["code_root"]
            state["prefix"] = value["prefix"]
            if part == "service":
                state["notifications"] = value.get("notifications", True)
            state["projects"] = sorted(set(state.get("projects", []) + [value["project"]]))
            _save(layout, state)
            return {
                "state": "installed",
                "part": part,
                "restart_clients_once_after_both_installed": True,
                **({"server_name": resource["server_name"]} if part != "service" else {}),
            }
        except Exception as error:
            state["parts"][part].update(
                state="failed",
                error=error.code if isinstance(error, RouteError) else type(error).__name__,
            )
            _save(layout, state)
            raise


def status(layout: StoreLayout, *, tasks: WindowsTasks | None = None) -> dict[str, Any]:
    state = installation(layout)
    parts = state.get("parts", {})
    flags = [v.get("state") for v in parts.values()]
    status_name = (
        "not_installed"
        if not parts
        else "installed"
        if all(parts.get(k, {}).get("state") == "installed" for k in MANAGED_PARTS)
        else "disabled"
        if all(v == "disabled" for v in flags)
        else "partial_install"
    )
    result: dict[str, Any] = {
        "format": "ach.b.lifecycle/1",
        "action": "status",
        "store": str(layout.root),
        "installation": {
            k: {
                field: v.get(field)
                for field in (
                    "state",
                    "project",
                    "path",
                    "scope",
                    "task_name",
                    "error",
                    "plan_sha256",
                    "server_name",
                    "server_names",
                    "registration_stage",
                )
            }
            for k, v in parts.items()
        },
        "state": status_name,
        "service": "unavailable",
    }
    for endpoint in MANAGED_ENDPOINTS:
        owned = parts.get(endpoint, {})
        if owned.get("state") in ("installed", "planned", "failed", "remove_failed"):
            result["installation"][endpoint].update(registration_status(owned, endpoint))
    # Only own fixed filenames, never enumerate development folders in this store.
    for filename, key in (
        ("b-upgrade-status.json", "upgrade"),
        ("b-service-origin.json", "service_origin"),
    ):
        path = layout.child(filename)
        if path.is_file():
            result[key] = read_document(path)
    from .client import call, connection

    try:
        reply = call(connection(layout), "/v1/status", timeout=2)
        if not isinstance(reply, dict):
            raise RouteError("service_unavailable")
        result["service"] = "running"
        result["service_status"] = reply
        # The durable status file can predate the newest boot.
        if isinstance(reply.get("endpoint_states"), dict):
            result["endpoint_states"] = reply["endpoint_states"]
        if isinstance(reply.get("session_scope"), dict):
            result["session_scope"] = reply["session_scope"]
    except Exception:
        pass
    task = state.get("parts", {}).get("service", {})
    if task.get("task_name"):
        current = (tasks or WindowsTasks()).query(task["task_name"])
        result["task"] = {k: v for k, v in current.items() if k != "xml"}
    return result


def inspection(layout: StoreLayout) -> dict[str, Any]:
    from .generation_lifecycle import inspect_generation
    from .qualification_generations import GenerationStore

    facts = inspect_generation(layout)
    store = GenerationStore(layout)
    current_generation = store.current()
    baseline_path = (
        store.active_path if current_generation else layout.child("messaging-compatibility.json")
    )
    baseline = (
        current_generation.value() if current_generation else json_doc(raw_file(baseline_path))
    )
    changes = []
    proposed = facts["generation"]
    if not current_generation or not baseline.get("enabled"):
        changes.append("activation")
    if any(baseline.get(k) != proposed.get(k) for k in (
        "binaries", "installed_desktops", "resources",
    )):
        changes.append("versions_paths_hashes")
    if any(baseline.get(k) != proposed.get(k) for k in (
        "code_root", "code_files", "code_identities",
    )):
        changes.append("product_code")
    if baseline.get("config_sha256") != proposed.get("config_sha256"):
        changes.append("configuration")
    # Capability observations (e.g. an idle client versus the active desktop relay)
    # belong to the running guard. They alone never require a republish.
    if not changes and any(
        baseline.get(k) != proposed.get(k)
        for k in baseline.keys() | proposed.keys() if k not in {"endpoint_states", "origin"}
    ):
        changes.append("qualification")
    candidate: dict[str, Any] = {
        "format": "agent-pigeon.upgrade-review/2",
        "state": "review_required" if changes else "no_changes",
        "store": str(layout.root),
        "baseline_sha256": file_digest(baseline_path) if baseline_path.exists() else None,
        "facts": facts,
        "changes": changes,
        "review": {
            "implementer": "",
            "reviewer": "",
            "implementation_checked": False,
            "review_checked": False,
            "cross_checked": False,
            "user_confirmed_nonversion_change": False,
        },
    }
    candidate["inspection_sha256"] = sha(json_bytes(candidate))
    return candidate


def _review_complete(report: dict[str, Any]) -> bool:
    review = report.get("review")
    if not isinstance(review, dict) or review.get("cross_checked") is not True:
        return False
    if report.get("format") == "ach.b.upgrade-review/1":
        return all(review.get(k) is True for k in ("codex_checked", "claude_checked"))
    if report.get("format") != "agent-pigeon.upgrade-review/2":
        return False
    # Record the actual two participants without prescribing a vendor or granting rights.
    if not all(review.get(k) is True for k in ("implementation_checked", "review_checked")):
        return False
    names = (review.get("implementer"), review.get("reviewer"))
    return (
        all(isinstance(n, str) and n.isprintable() and 0 < len(n.strip()) <= 128 for n in names)
        and len({" ".join(str(n).casefold().split()) for n in names}) == 2
    )


def apply_upgrade(
    layout: StoreLayout, report: dict[str, Any], expected: str, raw: bytes
) -> dict[str, Any]:
    if (
        not isinstance(report, dict)
        or sha(raw) != expected or report.get("store") != str(layout.root)
        or json_doc(raw) != report
    ):
        raise RouteError("review_changed")
    review = report.get("review", {})
    if not _review_complete(report):
        raise RouteError("review_required")
    current = inspection(layout)
    if current["facts"] != report.get("facts") or current["baseline_sha256"] != report.get(
        "baseline_sha256"
    ):
        raise RouteError("upgrade_inspection_stale")
    if (
        set(current["changes"]).intersection({"product_code", "configuration", "qualification"})
        and review.get("user_confirmed_nonversion_change") is not True
    ):
        raise RouteError("nonversion_confirmation_required")
    from .b_maintenance import service_action
    from .install_lock import InstallationLock

    with InstallationLock(layout):
        if inspection(layout) != current:
            raise RouteError("upgrade_inspection_stale")
        state = installation(layout)
        if not all(
            state.get("parts", {}).get(k, {}).get("state") == "installed"
            for k in MANAGED_PARTS
        ):
            raise RouteError("installation_incomplete")
        from .generation_lifecycle import publish_reviewed
        from .qualification_generations import GenerationStore

        facts = current["facts"]
        previous = GenerationStore(layout).current()
        if previous and not current["changes"]:
            return {
                "state": "already_current",
                "generation": previous.identifier,
                "client_restart_required": False,
            }
        running = service_action(layout, "status").get("state") == 4
        if running:
            service_action(layout, "stop")
        try:
            generation_id = publish_reviewed(layout, facts, lock_held=True)
        finally:
            if running:
                service_action(layout, "start")
    return {
        "state": "qualification_updated",
        "generation": generation_id,
        "client_restart_required": False,
    }
