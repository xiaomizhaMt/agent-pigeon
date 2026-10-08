"""Strict decoding for owned v1 records; external client formats belong to adapters."""

import math

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.gating import ExcludedCandidate, GateProject, GateSnapshot, PeerTitles
from agent_context_hub.domain.inventory_types import (
    HookScope,
    InventoryCoverage,
    InventoryMember,
    InventoryRead,
    TitleState,
)
from agent_context_hub.domain.legacy import LegacyBinding
from agent_context_hub.domain.models import (
    NativeIdentity,
    ProjectKey,
    RequestId,
    RequestState,
    ReviewRequest,
)
from agent_context_hub.domain.projects import ClientProject


def mapping(value: object) -> dict[str, object]:
    if not isinstance(value, dict) or not all(isinstance(k, str) for k in value):
        raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
    return value


def sequence(value: object) -> list[object]:
    if not isinstance(value, list):
        raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
    return value


def string(value: object) -> str:
    if not isinstance(value, str):
        raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
    return value


def integer(value: object) -> int:
    if type(value) is not int:
        raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
    return value


def number(value: object) -> float:
    if type(value) not in (int, float) or not isinstance(value, (int, float)):
        raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
    if not math.isfinite(value):
        raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
    return float(value)


def boolean(value: object) -> bool:
    if type(value) is not bool:
        raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
    return value


def identity(value: object) -> NativeIdentity:
    data = mapping(value)
    return NativeIdentity(
        string(data["endpoint"]),
        string(data["session_id"]),
        string(data["branch"]),
        integer(data["generation"]),
    )


def _optional_text(value: object, limit: int = 512) -> str | None:
    if value is None:
        return None
    result = string(value)
    if len(result) > limit or any(0xD800 <= ord(c) <= 0xDFFF for c in result):
        raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
    return result


def _limited(value: object, limit: int = 4000) -> list[object]:
    result = sequence(value)
    if len(result) > limit:
        raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
    return result


def _codes(value: object) -> tuple[str, ...]:
    result = tuple(string(i) for i in _limited(value, 64))
    if any(
        not c or len(c) > 80 or any(x not in "abcdefghijklmnopqrstuvwxyz_" for x in c)
        for c in result
    ):
        raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
    return result


def hook_scopes(value: object) -> tuple[HookScope, ...]:
    result = []
    for raw in _limited(value, 256):
        s = mapping(raw)
        ids = tuple(string(i) for i in _limited(s["identities"], 2000))
        result.append(
            HookScope(
                string(s["scope_id"]), string(s["endpoint"]), ProjectKey(string(s["project"])), ids
            )
        )
    if not result or len({s.scope_id for s in result}) != len(result):
        raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
    return tuple(result)


def inventory_read(value: object) -> InventoryRead:
    data = mapping(value)
    if integer(data["format_version"]) != 2:
        raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
    coverage = []
    for raw in _limited(data["coverage"], 256):
        c = mapping(raw)
        endpoint = string(c["endpoint"])
        ids = tuple(string(i) for i in _limited(c["identities"], 2000))
        if endpoint not in ("codex", "claude") or any(not i or len(i) > 512 for i in ids):
            raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
        coverage.append(
            InventoryCoverage(endpoint, ids, boolean(c["complete"]), _codes(c["issues"]))
        )
    members = []
    for raw in _limited(data["members"]):
        m = mapping(raw)
        p = mapping(m["project"])
        project = ClientProject(
            kind=string(p["kind"]),
            name=_optional_text(p["name"]),
            project_id=_optional_text(p["project_id"], 32767),
            directory=_optional_text(p["directory"], 32767),
            evidence=string(p["evidence"]),
            desktop_id=_optional_text(p["desktop_id"]),
            issue=_optional_text(p["issue"]),
            workspace_key=_optional_text(p["workspace_key"], 64),
            display_directory=None,
        )
        native = None if m["identity"] is None else identity(m["identity"])
        endpoint_hint = _optional_text(m["endpoint_hint"])
        actor = _optional_text(m["actor_id"])
        title = _optional_text(m["title"])
        try:
            state = TitleState(string(m["title_state"]))
        except ValueError as exc:
            raise HubError(ErrorCode.UNSUPPORTED_FORMAT) from exc
        if (
            (native.endpoint if native else endpoint_hint) not in ("codex", "claude")
            or native is None
            and not actor
            or native is not None
            and endpoint_hint not in (None, native.endpoint)
            or native is not None
            and native.endpoint == "codex"
            and actor not in (None, native.session_id)
            or native is not None
            and native.endpoint == "claude"
            and actor is not None
            and project.desktop_id not in (None, actor)
            or state == TitleState.KNOWN
            and (title is None or not title.strip())
            or state == TitleState.UNNAMED
            and title is not None
            and bool(title.strip())
        ):
            raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
        members.append(
            InventoryMember(
                native,
                title,
                state,
                project,
                endpoint_hint,
                actor,
                _optional_text(m["identity_issue"]),
                boolean(m["fields_trusted"]),
            )
        )
    return InventoryRead(
        tuple(members), boolean(data["complete"]), _codes(data["issues"]), tuple(coverage), 2
    )


def review_request(value: object) -> ReviewRequest:
    data = mapping(value)
    choice = data.get("choice")
    decided = data.get("decided_at")
    return ReviewRequest(
        RequestId(string(data["request_id"])),
        ProjectKey(string(data["project"])),
        string(data["title"]),
        string(data["detail"]),
        tuple(identity(item) for item in sequence(data["subjects"])),
        number(data["created_at"]),
        integer(data["revision"]),
        RequestState(string(data["state"])),
        None if choice is None else string(choice),
        None if decided is None else number(decided),
    )


def gate_snapshot(value: object) -> GateSnapshot:
    data = mapping(value)
    version = integer(data.get("format_version"))
    if version not in (1, 2, 3, 4):
        raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
    generation = integer(data["generation"])
    if generation < 0:
        raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
    projects = []
    for item in sequence(data["projects"]):
        project = mapping(item)
        peers = []
        for peer_item in sequence(project["peers"]):
            peer = mapping(peer_item)
            peers.append(
                PeerTitles(
                    string(peer["endpoint"]),
                    tuple(string(t) for t in sequence(peer["titles"])),
                    None if peer.get("identity") is None else identity(peer["identity"]),
                )
            )
            if peers[-1].identity is not None and peers[-1].identity.endpoint != peers[-1].endpoint:
                raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
        projects.append(
            GateProject(
                ProjectKey(string(project["project"])),
                tuple(identity(i) for i in sequence(project["related"])),
                tuple(peers),
                boolean(project["inventory_complete"]),
                tuple(
                    ExcludedCandidate(
                        identity(mapping(e)["left"]),
                        identity(mapping(e)["right"]),
                        string(mapping(e)["title"]),
                    )
                    for e in sequence(project.get("excluded", []))
                ),
                tuple(string(i) for i in sequence(project.get("related_desktops", []))),
            )
        )
    return GateSnapshot(
        string(data["store_id"]),
        generation,
        number(data["expires_at"]),
        tuple(projects),
        tuple(ProjectKey(string(i)) for i in sequence(data["reconciling"])),
        format_version=version,
        published_at=number(data["published_at"]),
        inventory=(None if data["inventory"] is None else inventory_read(data["inventory"]))
        if version in (3, 4)
        else None,
        native_scopes=hook_scopes(data["native_scopes"]) if version in (3, 4) else (),
        legacy_bindings=legacy_bindings(data["legacy_bindings"]) if version == 4 else (),
        legacy_configuration=string(data["legacy_configuration"]) if version == 4 else "",
    )


def legacy_bindings(value: object) -> tuple[LegacyBinding, ...]:
    rows = sequence(value)
    result = []
    for raw in rows:
        row = mapping(raw)
        if set(row) != {
            "pair_id",
            "left",
            "right",
            "proposal",
            "desktop_id",
            "configuration",
            "guard_revision",
        }:
            raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
        revision = integer(row["guard_revision"])
        if revision < 0:
            raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
        result.append(
            LegacyBinding(
                string(row["pair_id"]),
                identity(row["left"]),
                identity(row["right"]),
                boolean(row["proposal"]),
                None if row["desktop_id"] is None else string(row["desktop_id"]),
                None if row["configuration"] is None else string(row["configuration"]),
                revision,
            )
        )
    if len({b.pair_id for b in result}) != len(result):
        raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
    return tuple(result)
