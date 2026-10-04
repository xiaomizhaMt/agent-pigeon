"""Strict decoding for owned v1 records; external client formats belong to adapters."""

import math

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.gating import ExcludedCandidate, GateProject, GateSnapshot, PeerTitles
from agent_context_hub.domain.models import (
    NativeIdentity,
    ProjectKey,
    RequestId,
    RequestState,
    ReviewRequest,
)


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
    if integer(data.get("format_version")) not in (1, 2):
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
        format_version=integer(data["format_version"]),
        published_at=number(data["published_at"]),
    )
