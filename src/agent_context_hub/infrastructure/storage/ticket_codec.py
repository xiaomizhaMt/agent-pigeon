import json
import re
from dataclasses import asdict

from pydantic import TypeAdapter

from agent_context_hub.adapters.control_tickets import canonical, compact, read_projection
from agent_context_hub.domain.controls import ControlTicket
from agent_context_hub.domain.errors import ErrorCode, HubError

from .sync_codec import decode

TICKET = TypeAdapter(ControlTicket)
_HASH = re.compile(r"[0-9a-f]{64}\Z")


def decode_ticket(raw: str) -> ControlTicket:
    value = decode(TICKET, raw)
    if value.format_version not in (1, 2) or value.normalization_version != 1:
        raise HubError(ErrorCode.STORAGE_CORRUPT)
    if value.format_version == 1 and (
        value.arguments_sha256 is not None
        or value.result_sha256 is not None
        or value.command_sha256
    ):
        raise HubError(ErrorCode.STORAGE_CORRUPT)
    if value.format_version == 2 and (
        value.command_variants
        or any(
            not _HASH.fullmatch(v or "")
            for v in (value.arguments_sha256, value.result_sha256, *value.command_sha256)
        )
    ):
        raise HubError(ErrorCode.STORAGE_CORRUPT)
    if value.format_version == 2:
        args, result = read_projection(value.operation, value.arguments, value.result)
        if canonical(args) != canonical(value.arguments) or canonical(result) != canonical(
            value.result
        ):
            raise HubError(ErrorCode.STORAGE_CORRUPT)
    return value


def minimized_payload(value: ControlTicket) -> str:
    # Round-trip through the old persistent representation before fingerprinting.
    raw = json.dumps(asdict(value), ensure_ascii=False, allow_nan=False)
    decoded = decode_ticket(raw)
    try:
        result = compact(decoded) if decoded.format_version == 1 else decoded
        return json.dumps(asdict(result), ensure_ascii=False, allow_nan=False)
    except (ValueError, TypeError, UnicodeError) as exc:
        raise HubError(ErrorCode.STORAGE_CORRUPT) from exc
