"""Antigravity-managed receiver. The native environment never leaves the child process."""

import hashlib
import json
import os
import subprocess
import time
from typing import Any

from agent_context_hub.adapters.message_rounds import peer_reference
from agent_context_hub.domain.message_routes import MAX_MESSAGE_BYTES
from agent_context_hub.endpoints.antigravity.reader import AntigravityRecords, scope_tag, valid_id
from agent_context_hub.infrastructure.runtime.antigravity_bridge import native_paths
from agent_context_hub.infrastructure.runtime.client import call, connection
from agent_context_hub.infrastructure.runtime.paths import StoreLayout

EXCHANGE = "/v2/messaging/sidecar/exchange"


def invoke(action: str, key: str, *args: str) -> dict[str, Any]:
    if action not in ("get-conversation-metadata", "send-message") or not valid_id(key):
        raise ValueError("invalid operation")
    _, exe = native_paths()
    result = subprocess.run(
        [str(exe), "agentapi", action, key, *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=4,
        creationflags=subprocess.CREATE_NO_WINDOW,
        check=True,
    )
    if len(result.stdout) > 1024 * 1024:
        raise ValueError("agentapi result limit")
    value = json.loads(result.stdout)
    if not isinstance(value, dict) or value.get("error") or value.get("success") is False:
        raise ValueError("unconfirmed")
    return value


def verify(key: str, expected: str) -> bool:
    value = invoke("get-conversation-metadata", key)
    for data in (value, value.get("response"), value.get("payload")):
        if not isinstance(data, dict):
            continue
        wrapper = data.get("conversationMetadata") or data.get("conversation_metadata") or data
        if not isinstance(wrapper, dict) or not isinstance(wrapper.get("metadata"), dict):
            continue
        meta = wrapper["metadata"]
        for part in (value, data, wrapper, meta):
            if (part.get("conversationId") or part.get("conversation_id") or key) != key:
                return False
        project = meta.get("projectId") or meta.get("project_id")
        return expected == ("antigravity:" + project if project else "client-projectless")
    return False


def submit(
    command: dict[str, Any],
    provider: AntigravityRecords,
    prepared: tuple[str, str, str, float] | None = None,
) -> str:
    attempted = False
    try:
        key, text = command["key"], command["body"]
        parsed = peer_reference(text)
        if (
            not provider.accepts_id(key)
            or not parsed
            or parsed[0] != "peer"
            or parsed[1] != command["request"]
            or "\x00" in text
            or len(text.encode()) > MAX_MESSAGE_BYTES
            or hashlib.sha256(text.encode()).hexdigest() != command["sha256"]
            or not 0 < command["deadline"] - time.time() <= 3
            or not (
                verify(key, command["project"])
                if prepared is None
                else (
                    prepared[:3] == (key, command["project"], command["prepare_nonce"])
                    and 0 <= time.monotonic() - prepared[3] < 10
                )
            )
        ):
            return "not_sent"
        now = provider.metadata(key)
        project = "antigravity:" + now.project if now.project else "client-projectless"
        if (
            project != command["project"]
            or now.status != "CASCADE_RUN_STATUS_IDLE"
            or time.time() >= command["deadline"]
        ):
            return "not_sent"
        attempted = True
        invoke("send-message", key, text)
        return "accepted"
    except Exception:
        return "unknown" if attempted else "not_sent"


def run(layout: StoreLayout, sessions: tuple[str, ...]) -> int:
    if os.name != "nt" or not all(
        os.environ.get(k) for k in ("ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN")
    ):
        return 2
    if not sessions:
        return 2
    provider = AntigravityRecords(sessions)
    scope = scope_tag(sessions)
    prepared: tuple[str, str, str, float] | None = None
    report: dict[str, str] = {}
    while True:
        try:
            value = call(
                connection(layout),
                EXCHANGE,
                post=True,
                payload={"report": report, "scope": scope},
                timeout=9,
                total_timeout=10,
                control="mcp",
            )
            if not isinstance(value, dict):
                raise ValueError("invalid exchange")
            if report:
                if value.get("action") == "ack":
                    report = {}
                continue
            if value.get("action") == "prepare":
                prepared = None
                try:
                    key, project = value["key"], value["project"]
                    if provider.accepts_id(key) and verify(key, project):
                        prepared = key, project, value["nonce"], time.monotonic()
                except Exception:
                    pass
                report = {"nonce": value["nonce"], "result": "ready" if prepared else "not_sent"}
            elif value.get("action") == "deliver":
                check, prepared = prepared, None
                report = {
                    "nonce": value["nonce"],
                    "result": (submit(value, provider, check) if check else "not_sent"),
                }
            elif value.get("action") == "none":
                time.sleep(0.3)
        except Exception:
            # A transport failure only retries acknowledgement, never the native action.
            time.sleep(2)
