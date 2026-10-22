"""Portable B setup plans. Mutations are explicit and only touch owned resources."""

import json
import os
import time
from pathlib import Path
from typing import Any, cast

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
from .b_state import (
    installation as installation,
)
from .b_state import (
    layout_for as layout_for,
)
from .compatibility import read_document
from .files import json_bytes
from .lifecycle_files import (
    json_doc,
    own_entry,
    raw_file,
    sha,
    transform_client,
)
from .native_versions import (
    code_files,
    codex_modules,
    file_digest,
    file_identity,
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
) -> dict[str, Any]:
    project = project.resolve()
    if not project.is_dir() or part not in ("service", "codex", "claude"):
        raise RouteError("invalid_input")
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
        entry = client_entry(facts["prefix"], layout, part)
        owned = current.get("parts", {}).get(part, {})
        old = own_entry(before, part, str(project), scope)
        owned_entry = owned.get("entry", owned.get("resource", {}).get("entry"))
        if old is not None and (old != entry or owned_entry != entry):
            raise RouteError("owned_entry_conflict")
        if (
            old is not None
            and scope == "local"
            and str(project) not in owned.get("owned_projects", [owned.get("project")])
        ):
            raise RouteError("owned_entry_conflict")
        after = transform_client(before, part, entry, str(project), scope)
        resource = {
            "path": str(path),
            "entry": entry,
            "existing_entry": old,
            "scope": scope,
            "before_sha256": sha(before) if before is not None else None,
            "after_sha256": sha(after),
        }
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


def plan_fingerprint(value: dict[str, Any]) -> str:
    stable = json.loads(json.dumps(value))
    stable.pop("plan_sha256", None)
    if value["part"] != "service":
        stable["resource"].pop("before_sha256", None)
        stable["resource"].pop("after_sha256", None)
    stable.pop("outside_repo_creations", None)
    return sha(json_bytes(stable))


def resume_or_plan(
    layout: StoreLayout,
    project: Path,
    part: str,
    scope: str,
    expected: str,
    *,
    notifications: bool = True,
) -> dict[str, Any]:
    old = installation(layout).get("parts", {}).get(part, {})
    saved = old.get("plan")
    if saved and old.get("plan_sha256") == expected and old.get("state") in ("planned", "failed"):
        if saved["project"] != str(project.resolve()) or saved["facts"] != discover(layout):
            raise RouteError("installation_plan_changed")
        if part != "service" and saved["resource"]["scope"] != scope:
            raise RouteError("installation_plan_changed")
        if saved.get("notifications", True) != notifications:
            raise RouteError("installation_plan_changed")
        return cast(dict[str, Any], saved)
    return plan(layout, project, part, scope, notifications=notifications)


def apply_plan(
    layout: StoreLayout, value: dict[str, Any], expected: str, *, tasks: WindowsTasks | None = None
) -> dict[str, Any]:
    if value.get("plan_sha256") != expected or plan_fingerprint(value) != expected:
        raise RouteError("installation_plan_changed")
    part = value["part"]
    # Do not scan the store. Only standard initialization and named product files are used.
    layout.initialize()
    from .install_lock import InstallationLock

    with InstallationLock(layout):
        state = installation(layout)
        previous = state.setdefault("parts", {}).get(part, {})
        resource = value["resource"]
        if previous.get("state") == "installed" and value["project"] in state.get("projects", []):
            if (
                part != "service"
                and own_entry(
                    raw_file(Path(resource["path"])), part, value["project"], resource["scope"]
                )
                == resource["entry"]
            ):
                return {"state": "already_installed", "part": part}
            if part == "service" and raw_file(Path(resource["path"])) == json_bytes(
                resource["config"]
            ):
                task = (tasks or WindowsTasks()).query(resource["task_name"])
                if task.get("sha256") != previous.get("task_sha256"):
                    raise RouteError("owned_task_conflict")
                if same_task(task["xml"], resource["task_xml"]):
                    return {"state": "already_installed", "part": part}
        state["parts"][part] = {
            **previous,
            "state": "planned",
            "plan_sha256": expected,
            "project": value["project"],
            "resource": value["resource"],
            "plan": value,
        }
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
                before = raw_file(path)
                existing_entry = own_entry(before, part, value["project"], resource["scope"])
                if (
                    existing_entry != resource["existing_entry"]
                    and existing_entry != resource["entry"]
                ):
                    raise RouteError("owned_entry_changed")
                after = transform_client(
                    before, part, resource["entry"], value["project"], resource["scope"]
                )
                _write(layout, path, before, after, part + "-install")
                state["parts"][part].update(
                    entry=resource["entry"], scope=resource["scope"], path=str(path)
                )
                state["parts"][part]["owned_projects"] = sorted(
                    set(previous.get("owned_projects", []) + [value["project"]])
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
        if len(flags) == 3 and all(v == "installed" for v in flags)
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
                )
            }
            for k, v in parts.items()
        },
        "state": status_name,
        "service": "unavailable",
    }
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
        result["service"] = "running"
        result["service_status"] = reply
    except Exception:
        pass
    task = state.get("parts", {}).get("service", {})
    if task.get("task_name"):
        current = (tasks or WindowsTasks()).query(task["task_name"])
        result["task"] = {k: v for k, v in current.items() if k != "xml"}
    return result


def inspection(layout: StoreLayout) -> dict[str, Any]:
    facts = discover(layout)
    baseline_path = layout.child("messaging-compatibility.json")
    baseline = json_doc(raw_file(baseline_path))
    changes = []
    if baseline.get("binaries") != facts["binaries"] or baseline.get("resources", {}) != facts.get(
        "resources", {}
    ):
        changes.append("versions_paths_hashes")
    if baseline.get("installed_desktops", {}) != facts.get("installed_desktops", {}):
        if "versions_paths_hashes" not in changes:
            changes.append("versions_paths_hashes")
    if baseline.get("code_files") != facts["code_files"]:
        changes.append("product_code")
    candidate: dict[str, Any] = {
        "format": "ach.b.upgrade-review/1",
        "state": "review_required",
        "store": str(layout.root),
        "baseline_sha256": file_digest(baseline_path) if baseline_path.exists() else None,
        "facts": facts,
        "changes": changes,
        "review": {
            "codex_checked": False,
            "claude_checked": False,
            "cross_checked": False,
            "user_confirmed_nonversion_change": False,
        },
    }
    candidate["inspection_sha256"] = sha(json_bytes(candidate))
    return candidate


def apply_upgrade(
    layout: StoreLayout, report: dict[str, Any], expected: str, raw: bytes
) -> dict[str, Any]:
    if sha(raw) != expected or report.get("store") != str(layout.root):
        raise RouteError("review_changed")
    review = report.get("review", {})
    if not all(review.get(k) is True for k in ("codex_checked", "claude_checked", "cross_checked")):
        raise RouteError("review_required")
    current = inspection(layout)
    if current["facts"] != report.get("facts") or current["baseline_sha256"] != report.get(
        "baseline_sha256"
    ):
        raise RouteError("upgrade_inspection_stale")
    if (
        "product_code" in current["changes"]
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
            for k in ("service", "codex", "claude")
        ):
            raise RouteError("installation_incomplete")
        service_action(layout, "stop")
        facts = current["facts"]
        profile = dict(facts["profile"])
        profile.update(codex_qualified=True, claude_qualified=True)
        profile_path = layout.child("messaging-profile.json")
        _write(layout, profile_path, raw_file(profile_path), json_bytes(profile), "profile-upgrade")
        paths = (
            list(facts["code_files"])
            + [v["path"] for v in facts["binaries"].values()]
            + [str(profile_path)]
        ) + list(facts.get("resources", {}))
        record = {
            "format": "ach.native.compatibility/1",
            "enabled": True,
            "binaries": facts["binaries"],
            "code_files": facts["code_files"],
            "resources": facts.get("resources", {}),
            "installed_desktops": facts.get("installed_desktops", {}),
            "profile_sha256": file_digest(profile_path),
            "scheduler_required": True,
            "file_identities": {p: file_identity(Path(p)) for p in paths},
            "review_sha256": expected,
            "reviewed_at": time.time(),
        }
        compat_path = layout.child("messaging-compatibility.json")
        _write(
            layout, compat_path, raw_file(compat_path), json_bytes(record), "qualification-upgrade"
        )
        service_action(layout, "start")
    return {"state": "qualification_updated", "client_restart_required": False}
