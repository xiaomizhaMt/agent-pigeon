"""Bind internal qualification evidence to one permit using the existing Hub secret."""

import hashlib
import hmac
import json
from typing import Any

DOMAIN = b"ach.native.qualification-ticket/1\0"


def signed_ticket(secret: str, value: dict[str, Any]) -> dict[str, Any]:
    if not secret or "mac" in value:
        raise ValueError("qualification_ticket_invalid")
    raw = json.dumps(
        value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")
    ).encode("utf-8")
    if len(raw) > 24 * 1024:
        raise ValueError("qualification_ticket_limit")
    return {**value, "mac": hmac.new(secret.encode(), DOMAIN + raw, hashlib.sha256).hexdigest()}


def verified_ticket(secret: str, value: object) -> dict[str, Any]:
    if not isinstance(value, dict) or not isinstance(value.get("mac"), str):
        raise ValueError("qualification_ticket_invalid")
    body = {key: val for key, val in value.items() if key != "mac"}
    expected = signed_ticket(secret, body)["mac"]
    if not hmac.compare_digest(expected, value["mac"]):
        raise ValueError("qualification_ticket_invalid")
    return body
