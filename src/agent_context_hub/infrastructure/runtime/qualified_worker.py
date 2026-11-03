"""Verify a fixed internal permit without running Authenticode inside its deadline."""

import hashlib
import os
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

from agent_context_hub.adapters.qualification_ticket import verified_ticket

from agent_context_hub.domain.message_routes import ReplyNotice, RouteError, RouteSession, RouteTask

from .client import connection
from .generation_integrity import verify_code, verify_config
from .native_trust import trust_identity
from .paths import StoreLayout
from .qualification_generations import (
    ANCHOR_KEY,
    FORMAT,
    GenerationStore,
    canonical_bytes,
    document,
)
from .route_profiles import RouteProfiles
from .windows_process import process_info


def generation_profile(profile: RouteProfiles) -> bool:
    if not profile.compatibility_path:
        return False
    return document(Path(profile.compatibility_path)).get("format") == FORMAT


def verify_ticket(
    packet: dict[str, object],
    profile: RouteProfiles,
    session: RouteSession,
    item: RouteTask | ReplyNotice | None = None,
) -> dict[str, Any] | None:
    if not generation_profile(profile):
        return None
    try:
        layout = StoreLayout(Path(str(packet["service_runtime"])).parent)
        generation = GenerationStore(layout).load(str(profile.compatibility_sha256))
        if Path(str(profile.compatibility_path)) != generation.path:
            raise ValueError("generation_path")
        current = connection(layout)
        if current.instance_id != packet.get("service_instance_id"):
            raise ValueError("instance")
        anchor = item.anchor if item is not None else packet.get("qualification", {})
        if not isinstance(anchor, dict):
            raise ValueError("ticket")
        ticket = verified_ticket(current.token, anchor.get(ANCHOR_KEY))
        action = packet.get("action")
        expected_id = (
            (item.request_id if isinstance(item, RouteTask) else item.notification_id)
            if item
            else None
        )
        expected_mode = item.mode if isinstance(item, RouteTask) else "queue"
        if (
            ticket.get("generation") != generation.identifier
            or ticket.get("session_id") != session.session_id
            or ticket.get("native_id") != session.native_id
            or ticket.get("action") != action
            or ticket.get("item_id") != expected_id
            or ticket.get("mode") != expected_mode
            or ticket.get("body_sha256") != (item.envelope.body_sha256 if item else None)
            or item is not None
            and (
                ticket.get("permit_id") != item.permit_id
                or ticket.get("permit_at") != item.permit_at
            )
            or not 0 <= time.time() - ticket["permit_at"] <= 3
            or ticket.get("profile_sha256")
            != hashlib.sha256(canonical_bytes(asdict(profile))).hexdigest()
        ):
            raise ValueError("binding")
        value = generation.value()
        if value.get("enabled") is not True:
            raise ValueError("disabled")
        # Current pointer may have advanced. This one attempt belongs to its immutable G.
        verify_code(value)
        verify_config(value, layout.child("config.json"))
        proof = ticket["target"]
        for role in ("desktop", "cli"):
            fact = proof.get(role)
            if fact is None:
                if role == "cli" and (session.endpoint == "codex" or action == "wake"):
                    continue
                raise ValueError("missing_identity")
            if trust_identity(Path(fact["path"])) != fact["identity"]:
                raise ValueError("file_identity")
            if "pid" in fact and process_info(fact["pid"]).started_at != fact["started_at"]:
                raise ValueError("process_identity")
        return ticket
    except KeyError, TypeError, ValueError, OSError:
        raise RouteError("qualification_changed") from None


def verify_pipe_owner(ticket: dict[str, Any] | None, pid: int, path: str) -> None:
    if ticket is None:
        return
    desktop = ticket["target"]["desktop"]
    if desktop.get("pid") != pid or os.path.normcase(desktop["path"]) != os.path.normcase(path):
        raise RouteError("native_host_changed")
