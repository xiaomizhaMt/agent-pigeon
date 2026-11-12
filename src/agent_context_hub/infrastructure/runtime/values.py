"""Strict shared JSON value decoding, independent of retired gate state."""

import math

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.models import NativeIdentity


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
