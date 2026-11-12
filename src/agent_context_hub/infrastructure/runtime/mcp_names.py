"""Owned MCP-name transitions. Names and equal values alone never prove ownership."""

import json
from pathlib import Path
from typing import Any

from agent_context_hub.domain.message_routes import RouteError

from .files import atomic_write, json_bytes
from .lifecycle_files import (
    LEGACY_NAME,
    NAME,
    SERVER_NAMES,
    client_block,
    json_doc,
    own_entry,
    sha,
    transform_client,
)
from .paths import StoreLayout

FORMAT = "ach.mcp-name-plan/1"
ACTIVE = {"installed", "planned", "failed", "removing", "remove_failed"}


def pending_entry_update(owned: dict[str, Any]) -> bool:
    return bool(
        owned.get("state") in ("planned", "failed")
        and owned.get("plan", {}).get("resource", {}).get("registration", {}).get("action")
        == "update_entry"
    )


def cwd_only_change(previous: object, entry: dict[str, object]) -> bool:
    return bool(
        isinstance(previous, dict)
        and previous != entry
        and {k: v for k, v in previous.items() if k != "cwd"}
        == {k: v for k, v in entry.items() if k != "cwd"}
    )


def registered_projects(owned: dict[str, Any]) -> list[str]:
    values = owned.get("owned_projects")
    if values is None:
        project = owned.get("project")
        return [project] if isinstance(project, str) and project else []
    if not isinstance(values, list) or not all(isinstance(p, str) and p for p in values):
        raise RouteError("rollback_evidence_missing")
    return list(values)


def local_names(owned: dict[str, Any]) -> dict[str, str]:
    values = dict(owned.get("server_names", {}))
    for project in registered_projects(owned):
        values.setdefault(project, owned.get("server_name", LEGACY_NAME))
    if not all(isinstance(p, str) and name in SERVER_NAMES for p, name in values.items()):
        raise RouteError("unknown_owned_server_name")
    return values


def plan_fingerprint(value: dict[str, Any]) -> str:
    stable = json.loads(json.dumps(value))
    stable.pop("plan_sha256", None)
    if value["part"] != "service":
        stable["resource"].pop("before_sha256", None)
        stable["resource"].pop("after_sha256", None)
    stable.pop("outside_repo_creations", None)
    return sha(json_bytes(stable))


def archive_plan(layout: StoreLayout, value: dict[str, Any]) -> None:
    """Preserve whole snapshots; semantic plan IDs intentionally ignore unrelated usage."""
    raw = json_bytes(value)
    path = layout.child("manifests", "mcp-install-plan-" + sha(raw) + ".json")
    if path.exists():
        if path.read_bytes() != raw:
            raise RouteError("installation_history_changed")
    else:
        atomic_write(layout, path, raw)


def registered_name(owned: dict[str, Any], project: str, scope: str) -> str:
    value = owned.get("server_name", LEGACY_NAME)
    if scope == "local":
        value = owned.get("server_names", {}).get(project, value)
    if value not in SERVER_NAMES:
        raise RouteError("unknown_owned_server_name")
    return str(value)


def pending_plan(
    owned: dict[str, Any],
    endpoint: str,
    project: str,
    scope: str,
    path: str,
    entry: dict[str, object],
) -> dict[str, Any] | None:
    if owned.get("state") not in ("planned", "failed", "removing", "remove_failed"):
        return None
    saved = owned.get("plan")
    if not isinstance(saved, dict):
        return None
    resource = saved.get("resource", {})
    if not isinstance(resource, dict):
        raise RouteError("installation_journal_changed")
    proof = resource.get("registration")
    if proof is None:
        return None  # Old plans can own their recorded legacy key, never a second key.
    completed_history = (
        owned.get("state") in ("removing", "remove_failed")
        and isinstance(proof, dict)
        and proof.get("action") == "update_entry"
    )
    checked_entry = entry
    if completed_history:
        # Validate the completed plan against its installed entry, not the entry
        # requested by a new rollback plan. This history grants no pending write.
        historical_entry = resource.get("entry")
        if (
            endpoint != "codex" or scope != "user"
            or not isinstance(historical_entry, dict)
            or owned.get("entry") != historical_entry
            or owned.get("registration_stage") != "done"
        ):
            raise RouteError("installation_journal_changed")
        checked_entry = historical_entry
    if (
        saved.get("part") != endpoint
        or saved.get("project") != project
        or resource.get("scope") != scope
        or resource.get("path") != path
        or resource.get("entry") != checked_entry
        or owned.get("resource") != resource
        or owned.get("plan_sha256") != saved.get("plan_sha256")
        or saved.get("plan_sha256") != plan_fingerprint(saved)
        or not isinstance(proof, dict)
        or proof.get("format") != FORMAT
        or proof.get("endpoint") != endpoint
        or proof.get("scope") != scope
        or proof.get("project") != project
        or proof.get("entry_sha256") != sha(json_bytes(checked_entry))
        or proof.get("source_name") not in (None, *SERVER_NAMES)
        or proof.get("target_name") not in SERVER_NAMES
        or resource.get("server_name") != proof.get("target_name")
    ):
        raise RouteError("installation_journal_changed")
    if completed_history:
        return None
    if proof.get("action") == "update_entry":
        previous = resource.get("previous_entry")
        mode = resource.get("codex_cwd")
        if (
            owned.get("state") not in ("planned", "failed")
            or endpoint != "codex"
            or scope != "user"
            or not cwd_only_change(previous, entry)
            or owned.get("entry") != previous
            or proof.get("source_name") != proof.get("target_name")
            or proof.get("source_name") != registered_name(owned, project, scope)
            or resource.get("previous_entry_sha256") != sha(json_bytes(previous))
            or proof.get("previous_entry_sha256") != sha(json_bytes(previous))
            or resource.get("entry_sha256") != sha(json_bytes(entry))
            or mode != ("code-root" if "cwd" in entry else "none")
            or proof.get("codex_cwd") != mode
            or mode == "code-root"
            and entry["cwd"] != saved.get("code_root")
        ):
            raise RouteError("installation_journal_changed")
    return saved


def registration_plan(
    raw: bytes | None,
    endpoint: str,
    project: str,
    scope: str,
    path: str,
    entry: dict[str, object],
    owned: dict[str, Any],
    target: str = NAME,
    *,
    allow_missing: bool = False,
) -> dict[str, Any]:
    if target not in SERVER_NAMES or endpoint not in ("codex", "claude"):
        raise RouteError("invalid_server_name")
    if scope not in ("user", "local") or endpoint == "codex" and scope != "user":
        raise RouteError("invalid_scope")
    entries = {
        name: own_entry(raw, endpoint, project, scope, server_name=name) for name in SERVER_NAMES
    }
    resource = owned.get("resource", {})
    active = owned.get("state") in ACTIVE
    if active and (
        owned.get("path", resource.get("path")) != path
        or owned.get("scope", resource.get("scope", "user")) != scope
        or owned.get("plan", {}).get("part", endpoint) != endpoint
    ):
        raise RouteError("owned_entry_conflict")
    projects = registered_projects(owned)
    owns_scope = active and (scope == "user" or project in projects)
    source = registered_name(owned, project, scope) if owns_scope else None
    saved = pending_plan(owned, endpoint, project, scope, path, entry)
    proof = saved["resource"]["registration"] if saved else None
    previous = owned.get("entry", resource.get("entry"))
    if active and previous != entry:
        if endpoint != "codex" or scope != "user" or not cwd_only_change(previous, entry):
            raise RouteError("owned_entry_conflict")
        if source != target:
            raise RouteError("name_migration_required_first")
        continuing = proof is not None and proof.get("action") == "update_entry"
        # pending_plan has already verified this completed update's journal.
        completed_update = (
            owned.get("state") in ("removing", "remove_failed")
            and owned.get("plan", {}).get("resource", {}).get("registration", {}).get("action")
            == "update_entry"
        )
        if owned.get("state") != "installed" and not continuing and not completed_update:
            raise RouteError("owned_entry_conflict")
        if any(value is not None and name != target for name, value in entries.items()):
            raise RouteError("owned_entry_conflict")
        actual = entries[target]
        if actual is None:
            raise RouteError("owned_entry_missing")
        if actual == previous:
            action = "update_entry"
        elif actual == entry and continuing:
            action = "complete_record"
        else:
            raise RouteError("owned_entry_changed")
        return {
            "format": FORMAT,
            "endpoint": endpoint,
            "project": project,
            "scope": scope,
            "source_name": source,
            "target_name": target,
            "entry_sha256": sha(json_bytes(entry)),
            "previous_entry_sha256": sha(json_bytes(previous)),
            "codex_cwd": "code-root" if "cwd" in entry else "none",
            "action": action,
            "owned_names": [target],
            "entries": {
                n: sha(json_bytes(v)) if v is not None else None for n, v in entries.items()
            },
        }
    authorized = {source} if source is not None else set()
    if proof is not None:
        authorized.update(n for n in (proof["source_name"], proof["target_name"]) if n)
        if proof["source_name"] is not None and source != proof["source_name"]:
            raise RouteError("installation_journal_changed")
    present = []
    for name, value in entries.items():
        if value is None:
            continue
        if name not in authorized:
            raise RouteError("owned_entry_conflict")
        if value != entry:
            raise RouteError("owned_entry_changed")
        present.append(name)
    fresh_pending = proof is not None and proof["source_name"] is None
    if not present and owns_scope and not fresh_pending and not allow_missing:
        raise RouteError("owned_entry_missing")
    if not present and not owns_scope and not fresh_pending and target != NAME:
        raise RouteError("legacy_name_requires_owned_registration")
    if not present:
        action = "missing" if allow_missing else "install"
    elif present == [target]:
        action = "already_installed" if source == target else "complete_record"
    else:
        action = "cleanup_alias" if target in present else "rename"
    return {
        "format": FORMAT,
        "endpoint": endpoint,
        "project": project,
        "scope": scope,
        "source_name": source,
        "target_name": target,
        "entry_sha256": sha(json_bytes(entry)),
        "action": action,
        "owned_names": present,
        "entries": {n: sha(json_bytes(v)) if v is not None else None for n, v in entries.items()},
    }


def rewrite(
    raw: bytes | None,
    entry: dict[str, object],
    proof: dict[str, Any],
    *,
    remove: bool = False,
    previous_entry: dict[str, object] | None = None,
) -> bytes:
    """Called only with a just-verified registration_plan, before journaling new ownership."""
    endpoint, project, scope = (proof[k] for k in ("endpoint", "project", "scope"))
    names = proof["owned_names"]
    target = proof["target_name"]
    before = raw or b""
    if "previous_entry_sha256" in proof:
        if (
            remove
            or endpoint != "codex"
            or scope != "user"
            or names != [target]
            or proof["source_name"] != target
            or previous_entry is None
            or not cwd_only_change(previous_entry, entry)
            or sha(json_bytes(previous_entry)) != proof["previous_entry_sha256"]
            or sha(json_bytes(entry)) != proof["entry_sha256"]
        ):
            raise RouteError("installation_journal_changed")
        old, new = client_block(previous_entry, target), client_block(entry, target)
        if proof["action"] == "complete_record":
            if before.count(new) != 1 or old in before:
                raise RouteError("owned_entry_changed")
            return before
        if proof["action"] != "update_entry" or before.count(old) != 1 or new in before:
            raise RouteError("owned_entry_changed")
        after = before.replace(old, new, 1)
        if (
            after.replace(new, b"", 1) != before.replace(old, b"", 1)
            or own_entry(after, endpoint, project, scope, server_name=target) != entry
        ):
            raise RouteError("unrelated_configuration_changed")
        return after
    if remove and not names:
        return before
    if endpoint == "codex" and names:
        after, stripped = before, before
        for name in names:
            block = client_block(entry, name)
            if before.count(block) != 1:
                raise RouteError("owned_entry_changed")
            stripped = stripped.replace(block, b"", 1)
        if remove or target in names:
            for name in names:
                if remove or name != target:
                    after = after.replace(client_block(entry, name), b"", 1)
        else:
            first, *others = names
            after = after.replace(client_block(entry, first), client_block(entry, target), 1)
            for name in others:
                after = after.replace(client_block(entry, name), b"", 1)
        remaining = after if remove else after.replace(client_block(entry, target), b"", 1)
        if remaining != stripped:
            raise RouteError("unrelated_configuration_changed")
        return after
    if endpoint == "codex":
        return (
            before
            if remove
            else transform_client(
                before,
                endpoint,
                entry,
                project,
                scope,
                server_name=target,
            )
        )
    doc = json_doc(raw)
    location = doc
    if scope == "local":
        location = doc.setdefault("projects", {}).setdefault(project, {})
    servers = location.setdefault("mcpServers", {})
    for name in names:
        servers.pop(name, None)
    if not remove:
        servers[target] = entry
    return (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode()


def write_name_record(
    record: dict[str, Any],
    previous: dict[str, Any],
    project: str,
    scope: str,
    target: str,
) -> None:
    if scope == "local":
        names = local_names(previous)
        names[project] = target
        record["server_names"] = names
    record["server_name"] = target
    record["registration_stage"] = "done"


def registration_status(owned: dict[str, Any], endpoint: str) -> dict[str, Any]:
    resource = owned.get("resource", {})
    scope = owned.get("scope", resource.get("scope", "user"))
    projects = registered_projects(owned) if scope == "local" else [owned.get("project")]
    views = []
    from .lifecycle_files import raw_file

    try:
        path = str(owned.get("path", resource.get("path", "")))
        entry = owned.get("entry", resource.get("entry"))
        updating = pending_entry_update(owned)
        if updating:
            entry = resource.get("entry")
        if not entry or not all(isinstance(p, str) and p for p in projects):
            raise RouteError("rollback_evidence_missing")
        raw = raw_file(Path(path))
        for project in projects:
            if not isinstance(project, str):
                raise RouteError("rollback_evidence_missing")
            proof = registration_plan(raw, endpoint, project, scope, path, entry, owned)
            actual = proof["owned_names"]
            views.append(
                {
                    "project": project,
                    "server_names": actual,
                    "state": "current" if actual == [NAME] else "pending_name_migration",
                }
            )
        result: dict[str, Any] = {
            "registrations": views,
            "name_migration_pending": any(v["state"] != "current" for v in views),
            "registration_error": None,
        }
        if endpoint == "codex":
            actual = own_entry(
                raw, endpoint, str(projects[0]), scope, server_name=proof["target_name"]
            )
            current_entry = actual if isinstance(actual, dict) else entry
            result.update(
                entry_cwd=current_entry.get("cwd"),
                entry_update_pending="cwd" not in current_entry,
                entry_update_in_progress=updating,
                entry_update_note=(
                    "条目更新尚未完成，请用原计划续做。"
                    if updating
                    else (
                        "可按默认建议更新为代码根 cwd；不是安装失败，不会自动更新。"
                        if "cwd" not in current_entry
                        else "已显式设置启动目录。"
                    )
                ),
            )
        return result
    except (OSError, ValueError, RouteError) as error:
        return {
            "registrations": views,
            "name_migration_pending": None,
            "registration_error": error.code
            if isinstance(error, RouteError)
            else "configuration_unavailable",
        }
