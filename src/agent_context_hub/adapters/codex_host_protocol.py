"""Version-specific Desktop IPC messages. No model turn or user identity is fabricated."""

import json
import struct
from typing import Protocol, cast
from uuid import uuid4

from agent_context_hub.domain.message_routes import MAX_MESSAGE_BYTES, RouteEnvelope, RouteError

from .codex_delegation import unbubble
from .native_rejections import NativeRejection


def obj(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


VERSIONS = {
    "initialize": 0,
    "thread-owner-discovery": 1,
    "thread-follower-start-turn": 2,
    "thread-follower-steer-turn": 1,
    "thread-follower-read-model-settings": 1,
}
MAX_FRAME = 1024 * 1024


class HostChannel(Protocol):
    def write(self, raw: bytes) -> None: ...
    def read(self, length: int) -> bytes: ...


def encode_frame(message: dict[str, object]) -> bytes:
    raw = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode()
    if len(raw) > MAX_FRAME:
        raise RouteError("native_frame_limit")
    return struct.pack("<I", len(raw)) + raw


def read_frame(channel: HostChannel) -> dict[str, object]:
    length = struct.unpack("<I", channel.read(4))[0]
    if not 0 < length <= MAX_FRAME:
        raise RouteError("native_frame_limit")
    try:
        value = json.loads(channel.read(length))
        if not isinstance(value, dict):
            raise ValueError("frame")
        return {str(k): v for k, v in value.items()}
    except ValueError, TypeError, RecursionError:
        raise RouteError("native_schema_changed") from None


def submission(target_id: str, envelope: RouteEnvelope, mode: str) -> tuple[str, dict[str, object]]:
    bridge = unbubble(envelope.body)
    if (
        bridge is None
        and envelope.body.startswith("<codex_delegation>")
        and "<ach_bridge" in envelope.body
    ):
        raise RouteError("native_input_unqualified")
    if bridge is not None and bridge[0] != target_id:
        raise RouteError("native_origin_mismatch")
    output = {
        "namespace": "codex_app" if bridge is not None else "agent_context_hub",
        "name": "send_message_to_thread" if bridge is not None else "peer_message",
        "output": envelope.body,
        "retain": True,
    }
    if mode == "queue":
        return "thread-follower-start-turn", {
            "conversationId": target_id,
            "turnStart": {
                "request": {
                    "threadId": target_id,
                    "input": [],
                    "toolOutput": output,
                    "turnTrigger": "agent_context_hub_message",
                    "clientUserMessageId": envelope.message_id,
                },
                "context": {"inheritThreadSettings": True},
            },
        }
    if mode == "insert":
        return "thread-follower-steer-turn", {
            "conversationId": target_id,
            "input": [],
            "toolOutput": output,
            "clientUserMessageId": envelope.message_id,
            # The native steer handler reads restoreMessage.context even for tool output.
            # Omit workspace, model and permission fields so the target retains its settings.
            "restoreMessage": {
                "id": envelope.message_id,
                "context": {"turnTrigger": "agent_context_hub_message"},
            },
        }
    raise RouteError("delivery_mode_unavailable")


def check_submission_size(target_id: str, envelope: RouteEnvelope, mode: str) -> None:
    method, params = submission(target_id, envelope, mode)
    worst = {
        "type": "request",
        "requestId": "x" * 36,
        "sourceClientId": "x" * 128,
        "targetClientId": "x" * 128,
        "version": VERSIONS[method],
        "method": method,
        "params": params,
        "timeoutMs": 3000,
    }
    if len(encode_frame(worst)) > MAX_MESSAGE_BYTES:
        raise RouteError("message_too_large")


class CodexHostProtocol:
    def __init__(self, channel: HostChannel) -> None:
        self.channel = channel
        self.client_id = "uninitialized"
        self.attempted = False

    def request(
        self,
        method: str,
        params: dict[str, object],
        *,
        owner: str | None = None,
        mutates: bool = False,
    ) -> dict[str, object]:
        if method not in VERSIONS:
            raise RouteError("native_method_not_allowed")
        rid = str(uuid4())
        message: dict[str, object] = {
            "type": "request",
            "requestId": rid,
            "sourceClientId": self.client_id,
            "version": VERSIONS[method],
            "method": method,
            "params": params,
            "timeoutMs": 3000,
        }
        if owner is not None:
            message["targetClientId"] = owner
        raw = encode_frame(message)
        if mutates:
            if self.attempted:
                raise RouteError("native_permit_already_used")
            if len(raw) > MAX_MESSAGE_BYTES:
                raise RouteError("message_too_large")
            self.attempted = True  # A partial or failed write is already an unknown attempt.
        self.channel.write(raw)
        for _ in range(64):
            response = read_frame(self.channel)
            if response.get("type") != "response" or response.get("requestId") != rid:
                continue
            if response.get("resultType") != "success":
                code = response.get("error")
                if code in (
                    "no-client-found",
                    "client-disconnected",
                    "client-cannot-handle-request",
                ):
                    raise NativeRejection("native_owner_unavailable", method, code)
                raise NativeRejection("native_rejected", method, code)
            if response.get("method") != method:
                raise RouteError("native_response_mismatch")
            if owner is not None and response.get("handledByClientId") != owner:
                raise RouteError("native_owner_changed")
            return response
        raise RouteError("native_response_unavailable")

    def initialize(self) -> None:
        response = self.request("initialize", {"clientType": "agent-context-hub"})
        value = obj(response.get("result")).get("clientId")
        if not isinstance(value, str) or not value or len(value) > 128:
            raise RouteError("native_schema_changed")
        self.client_id = value

    def owner(self, target_id: str) -> str:
        response = self.request(
            "thread-owner-discovery", {"hostId": "local", "conversationId": target_id}
        )
        owner = response.get("handledByClientId")
        if not isinstance(owner, str) or not owner or len(owner) > 128:
            raise RouteError("native_owner_unavailable")
        if obj(response.get("result")).get("supportsUntrustedAppInput") is not True:
            raise RouteError("native_untrusted_input_unavailable")
        return owner

    def send(self, target_id: str, envelope: RouteEnvelope, mode: str, owner: str) -> None:
        method, params = submission(target_id, envelope, mode)
        self.request(method, params, owner=owner, mutates=True)
