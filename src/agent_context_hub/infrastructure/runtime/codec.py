"""Strict decoding for owned v1 records; external client formats belong to adapters."""

import math

from agent_context_hub.domain.errors import ErrorCode, HubError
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




