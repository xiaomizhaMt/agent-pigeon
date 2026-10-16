"""Versioned fingerprints of the exact JSON comparison, with minimal read provenance."""

import hashlib
import json
from dataclasses import replace

from agent_context_hub.domain.controls import MESSAGE_OPERATIONS, ControlTicket


def canonical(value: object) -> str | None:
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
    except ValueError, TypeError, RecursionError:
        return None


def digest(value: object) -> str | None:
    text = canonical(value)
    if text is None:
        return None
    try:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()
    except UnicodeError:
        return None


def command_digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def read_projection(
    operation: str, arguments: dict[str, object], result: dict[str, object]
) -> tuple[dict[str, object], dict[str, object]]:
    if operation in MESSAGE_OPERATIONS:
        message_args: dict[str, object] = {
            key: arguments[key]
            for key in ("request_id", "request_key", "binding_id")
            if key in arguments and isinstance(arguments[key], str)
        }
        receipt = result.get("receipt")
        request_id = (
            receipt.get("request_id") if isinstance(receipt, dict) else result.get("request_id")
        )
        short: dict[str, object] = {
            key: value
            for key, value in (
                ("request_id", request_id),
                ("reply_sha256", result.get("reply_sha256")),
            )
            if isinstance(value, str)
        }
        return message_args, short
    keys = {
        "read_delivery": ("delivery_id", "index", "target_session"),
        "read": ("snapshot_id", "ordinal", "sha256"),
        "read_session": ("snapshot_id",),
        "search": ("snapshot_id",),
    }.get(operation, ())
    # Only scalars belong in reference fields. Invalid shapes remain invalid,
    # without retaining arbitrary objects in purported identifier fields.
    args = {
        key: arguments[key]
        for key in keys
        if key in arguments and type(arguments[key]) in (str, int, float, bool, type(None))
    }
    if operation not in ("read_session", "search"):
        return args, {}
    field = "records" if operation == "read_session" else "hits"
    if field not in result:
        return args, {}
    rows = result.get(field)
    if not isinstance(rows, list):
        return args, {field: None}
    pointers: list[object] = []
    for row in rows:
        if not isinstance(row, dict):
            return args, {field: None}
        pointer = row if field == "records" else row.get("evidence")
        if not isinstance(pointer, dict):
            return args, {field: None}
        names = (
            ("ordinal", "sha256") if field == "records" else ("snapshot_id", "ordinal", "sha256")
        )
        if any(
            key not in pointer or type(pointer[key]) not in (str, int, float, bool, type(None))
            for key in names
        ):
            return args, {field: None}
        projected = {key: pointer[key] for key in names}
        pointers.append(projected if field == "records" else {"evidence": projected})
    return args, {field: pointers}


def compact(ticket: ControlTicket) -> ControlTicket:
    if ticket.format_version != 1 or ticket.normalization_version != 1:
        raise ValueError("ticket_version")
    args_hash, result_hash = digest(ticket.arguments), digest(ticket.result)
    if args_hash is None or result_hash is None:
        raise ValueError("ticket_json")
    args, result = read_projection(ticket.operation, ticket.arguments, ticket.result)
    return replace(
        ticket,
        arguments=args,
        result=result,
        command_variants=(),
        format_version=2,
        arguments_sha256=args_hash,
        result_sha256=result_hash,
        command_sha256=tuple(command_digest(c) for c in ticket.command_variants),
    )
