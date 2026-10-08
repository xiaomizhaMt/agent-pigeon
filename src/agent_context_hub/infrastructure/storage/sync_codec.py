import json
from dataclasses import asdict

from pydantic import TypeAdapter, ValidationError

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.gating import ExcludedCandidate, GateProject, PeerTitles
from agent_context_hub.domain.models import ProjectKey
from agent_context_hub.domain.sync import Delivery, NativeReceipt, Pair

PAIR = TypeAdapter(Pair)
DELIVERY = TypeAdapter(Delivery)
RECEIPT = TypeAdapter(NativeReceipt)


def encode(value: Pair | Delivery | NativeReceipt) -> str:
    data = asdict(value)
    if isinstance(value, Pair) and value.format_version < 8:
        if (
            value.retirement is not None
            or value.predecessors
            or value.successor_issues
            or value.state == "retired"
        ):
            raise HubError(ErrorCode.STORAGE_CORRUPT)
        data.pop("retirement")
        data.pop("predecessors")
        data.pop("successor_issues")
    if isinstance(value, Pair) and value.format_version < 5:
        if value.last_order is not None or any(
            member.scope_key is not None for member in (value.left, value.right)
        ):
            raise HubError(ErrorCode.STORAGE_CORRUPT)
        data.pop("last_order")
        for side in ("left", "right"):
            data[side].pop("scope_key")
            project = data.get(side + "_project")
            if project is not None:
                project.pop("display_directory")
    if isinstance(value, Pair) and value.format_version < 6:
        for side in ("left", "right"):
            if data[side]["active_boundary"] is not None:
                raise HubError(ErrorCode.STORAGE_CORRUPT)
            data[side].pop("active_boundary")
    if isinstance(value, Pair) and value.format_version < 7:
        for side in ("left", "right"):
            if data[side]["carried_known"] or data[side]["carried_from"] is not None:
                raise HubError(ErrorCode.STORAGE_CORRUPT)
            data[side].pop("carried_known")
            data[side].pop("carried_from")
    if isinstance(value, Delivery) and value.format_version < 3:
        if value.superseded_by is not None:
            raise HubError(ErrorCode.STORAGE_CORRUPT)
        data.pop("superseded_by")
    if isinstance(value, Delivery) and value.format_version < 4:
        if value.warnings:
            raise HubError(ErrorCode.STORAGE_CORRUPT)
        data.pop("warnings")
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def decode[T](adapter: TypeAdapter[T], raw: str) -> T:
    try:
        result = adapter.validate_json(raw, strict=True, extra="forbid")
        if isinstance(result, Pair) and result.format_version not in (1, 2, 3, 4, 5, 6, 7, 8):
            raise ValueError("unknown_version")
        if isinstance(result, Pair) and (
            (result.state == "retired") != (result.retirement is not None)
            or result.format_version < 8
            and bool(result.predecessors or result.successor_issues or result.retirement)
        ):
            raise ValueError("retirement_format")
        if isinstance(result, Delivery) and result.format_version not in (1, 2, 3, 4, 5):
            raise ValueError("unknown_version")
        if (
            isinstance(result, Delivery)
            and result.status == "cancelled"
            and result.format_version < 5
        ):
            raise ValueError("cancellation_format")
        if isinstance(result, Delivery) and result.transform_version not in (1, 2):
            raise ValueError("unknown_transform")
        return result
    except (ValidationError, ValueError, TypeError, HubError) as exc:
        raise HubError(ErrorCode.STORAGE_CORRUPT) from exc


def gate_projects(pairs: tuple[Pair, ...]) -> tuple[GateProject, ...]:
    projects: dict[ProjectKey, GateProject] = {}
    for pair in pairs:
        if pair.state == "retired":
            continue
        claude_project = (
            pair.left_project if pair.left.identity.endpoint == "claude" else pair.right_project
        )
        desktop_id = pair.claude_desktop_id or (
            claude_project.desktop_id if claude_project else None
        )
        for workdir in dict.fromkeys((pair.left.lock_key, pair.right.lock_key)):
            old = projects.get(workdir, GateProject(workdir))
            projects[workdir] = GateProject(
                workdir,
                old.related
                if pair.state == "rejected"
                else tuple(dict.fromkeys((*old.related, pair.left.identity, pair.right.identity))),
                (
                    *old.peers,
                    PeerTitles(pair.left.identity.endpoint, (pair.title,), pair.left.identity),
                    PeerTitles(pair.right.identity.endpoint, (pair.title,), pair.right.identity),
                ),
                False,
                (
                    *old.excluded,
                    *(
                        (ExcludedCandidate(pair.left.identity, pair.right.identity, pair.title),)
                        if pair.state == "rejected"
                        else ()
                    ),
                ),
                tuple(
                    dict.fromkeys(
                        (
                            *old.related_desktops,
                            *((desktop_id,) if desktop_id and pair.state != "rejected" else ()),
                        )
                    )
                ),
            )
    return tuple(projects.values())
