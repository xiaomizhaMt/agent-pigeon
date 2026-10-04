"""User-controlled pause and draft access, available without a running service."""

import hashlib
import json
import re
from pathlib import Path

from agent_context_hub.domain.errors import ErrorCode, HubError

from .files import atomic_write, json_bytes
from .json_fields import JsonFields
from .paths import StoreLayout, normalized_project

_ID = re.compile(r"^[0-9a-f]{32}$")


def scope_id(project: Path) -> str:
    return hashlib.sha256(str(normalized_project(str(project))).encode("utf-8")).hexdigest()


def is_scope_paused(layout: StoreLayout, identifier: str) -> bool:
    key = hashlib.sha256(identifier.encode("utf-8")).hexdigest()
    path = layout.child("pause-scope-" + key + ".json")
    if not path.exists():
        return False
    data = json.loads(path.read_text(encoding="utf-8"))
    if data != {"format_version": 1, "scope_id": identifier, "paused": True}:
        raise HubError(ErrorCode.CONFIGURATION)
    return True


def set_scope_paused(layout: StoreLayout, identifier: str, paused: bool) -> dict[str, object]:
    if not identifier or len(identifier) > 128:
        raise HubError(ErrorCode.INVALID_INPUT)
    key = hashlib.sha256(identifier.encode("utf-8")).hexdigest()
    path = layout.child("pause-scope-" + key + ".json")
    if paused:
        layout.initialize()
        atomic_write(
            layout, path, json_bytes({"format_version": 1, "scope_id": identifier, "paused": True})
        )
    else:
        path.unlink(missing_ok=True)
    return {
        "scope_id": identifier,
        "paused": paused,
        "coverage_changed": False,
        "input_submitted": False,
    }


def is_paused(layout: StoreLayout, project: Path) -> bool:
    path = layout.child("pause-" + scope_id(project) + ".json")
    if not path.exists():
        return False
    data = json.loads(path.read_text(encoding="utf-8"))
    if data != {"format_version": 1, "scope_id": scope_id(project), "paused": True}:
        raise HubError(ErrorCode.CONFIGURATION)
    return True


def set_paused(layout: StoreLayout, project: Path, paused: bool) -> dict[str, object]:
    key = scope_id(project)
    path = layout.child("pause-" + key + ".json")
    if paused:
        layout.initialize()
        atomic_write(
            layout, path, json_bytes({"format_version": 1, "scope_id": key, "paused": True})
        )
    else:
        path.unlink(missing_ok=True)
    return {"scope_id": key, "paused": paused, "coverage_changed": False, "input_submitted": False}


def drafts(layout: StoreLayout) -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    for path in sorted(layout.child("drafts").glob("*.json")):
        if not _ID.fullmatch(path.stem):
            continue
        try:
            fields = JsonFields(path.read_text(encoding="utf-8")).root
            if fields.get("format_version") != 1 or fields.get("draft_id") != path.stem:
                raise ValueError("draft")
            result.append(
                {
                    "draft_id": path.stem,
                    "saved_at": fields.get("saved_at"),
                    "reason": fields.get("reason"),
                    "status": "saved",
                }
            )
        except OSError, ValueError, TypeError, HubError:
            result.append({"draft_id": path.stem, "status": "unavailable"})
    return result


def draft(layout: StoreLayout, identifier: str) -> dict[str, object]:
    if not _ID.fullmatch(identifier):
        raise HubError(ErrorCode.INVALID_INPUT)
    try:
        fields = JsonFields(
            layout.child("drafts", identifier + ".json").read_text(encoding="utf-8")
        ).root
        if fields.get("format_version") != 1 or fields.get("draft_id") != identifier:
            raise ValueError("draft")
        prompt = fields.get("prompt")
        if not isinstance(prompt, str):
            raise ValueError("prompt")
        return {"draft_id": identifier, "prompt": prompt, "input_submitted": False}
    except (OSError, ValueError, TypeError, HubError) as exc:
        raise HubError(ErrorCode.STORAGE_UNAVAILABLE) from exc
