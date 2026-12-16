"""Endpoint capabilities and read-only identities, independent of message authority."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from .errors import ErrorCode, HubError


class EndpointCapability(StrEnum):
    CONTEXT_READ = "context_read"
    ORIGINATE_TASKS = "originate_tasks"
    ACCEPT_TASKS = "accept_tasks"
    OBSERVE_REPLIES = "observe_replies"
    WAKE = "wake"
    HIDDEN_REPLY_NOTICE = "hidden_reply_notice"
    HUMAN_EVENTS = "human_events"
    MANAGED_INSTALL = "managed_install"
    COMPATIBILITY = "compatibility"


class SupportLevel(StrEnum):
    READ_ONLY = "context_read_only"
    ONLINE_MESSAGING = "online_messaging"
    MESSAGING_WITH_WAKE = "messaging_with_wake"


def endpoint_name(value: str) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= 64
        and "a" <= value[0] <= "z"
        and all(c in "abcdefghijklmnopqrstuvwxyz0123456789_-" for c in value)
    )


def bounded_text(value: str, limit: int) -> bool:
    if not isinstance(value, str) or not 0 < len(value) <= limit:
        return False
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        return False
    try:
        return len(value.encode("utf-8", errors="strict")) <= limit
    except UnicodeError:
        return False


@dataclass(frozen=True)
class ContextSourceIdentity:
    """Lookup key for context reading; never a CallerProof or a RouteSession.

    This checks the shared envelope only. The registered endpoint must validate
    its native identifier before discovery or reading. No authority follows from
    parsing this key, even when its spelling matches a messaging session ID.
    """

    endpoint: str
    native_id: str

    def __post_init__(self) -> None:
        if not endpoint_name(self.endpoint) or not bounded_text(self.native_id, 512):
            raise HubError(ErrorCode.INVALID_INPUT)

    @property
    def key(self) -> str:
        return self.endpoint + ":" + self.native_id

    @property
    def session_id(self) -> str:
        """Stable identifier used in source listings."""
        return self.native_id

    @classmethod
    def parse(cls, value: str) -> ContextSourceIdentity:
        if not isinstance(value, str):
            raise HubError(ErrorCode.INVALID_INPUT)
        endpoint, separator, native_id = value.partition(":")
        if not separator:
            raise HubError(ErrorCode.INVALID_INPUT)
        return cls(endpoint, native_id)

    def document(self) -> dict[str, str]:
        return {
            "format": "agent-pigeon.context-source/1",
            "endpoint": self.endpoint,
            "native_id": self.native_id,
        }

    @classmethod
    def from_document(cls, value: dict[str, str]) -> ContextSourceIdentity:
        if (
            set(value) != {"format", "endpoint", "native_id"}
            or value["format"] != "agent-pigeon.context-source/1"
        ):
            raise HubError(ErrorCode.INVALID_INPUT)
        return cls(value["endpoint"], value["native_id"])


@dataclass(frozen=True)
class EndpointDescription:
    name: str
    display_name: str
    capabilities: frozenset[EndpointCapability]

    def __post_init__(self) -> None:
        if (
            not endpoint_name(self.name)
            or not bounded_text(self.display_name, 128)
            or not isinstance(self.capabilities, frozenset)
            or any(not isinstance(c, EndpointCapability) for c in self.capabilities)
        ):
            raise HubError(ErrorCode.INVALID_INPUT)

    def document(self) -> dict[str, object]:
        level = self.support_level
        return {
            "name": self.name,
            "display_name": self.display_name,
            "capabilities": sorted(cap.value for cap in self.capabilities),
            "support_level": level.value if level is not None else None,
        }

    def supports(self, capability: EndpointCapability) -> bool:
        return capability in self.capabilities

    @property
    def support_level(self) -> SupportLevel | None:
        online = {
            EndpointCapability.ORIGINATE_TASKS,
            EndpointCapability.ACCEPT_TASKS,
            EndpointCapability.OBSERVE_REPLIES,
            EndpointCapability.COMPATIBILITY,
        }
        if online <= self.capabilities:
            if EndpointCapability.WAKE in self.capabilities:
                return SupportLevel.MESSAGING_WITH_WAKE
            return SupportLevel.ONLINE_MESSAGING
        if EndpointCapability.CONTEXT_READ in self.capabilities:
            return SupportLevel.READ_ONLY
        # Partial combinations stay explicit capabilities, not a fourth complete-support claim.
        return None


@dataclass(frozen=True)
class MessageEndpoint(EndpointDescription):
    """Static routing rules. A declaration never grants runtime permission."""

    transport: Literal["desktop", "receiver", "sidecar"]
    route_id: str
    desktop_id: bool = False

    def supports_notice(self, *, relay: bool) -> bool:
        if self.transport == "desktop":
            return not relay
        return self.transport == "receiver"


_ONLINE = frozenset({
    EndpointCapability.CONTEXT_READ,
    EndpointCapability.ORIGINATE_TASKS,
    EndpointCapability.ACCEPT_TASKS,
    EndpointCapability.OBSERVE_REPLIES,
    EndpointCapability.COMPATIBILITY,
})
_MANAGED = _ONLINE | {
    EndpointCapability.HUMAN_EVENTS, EndpointCapability.MANAGED_INSTALL, EndpointCapability.WAKE,
}
CODEX = MessageEndpoint("codex", "Codex", _MANAGED, "desktop", "codex_desktop_host_ipc")
CLAUDE = MessageEndpoint(
    "claude", "Claude", _MANAGED | {EndpointCapability.HIDDEN_REPLY_NOTICE},
    "receiver", "claude_own_receiver", desktop_id=True,
)
ANTIGRAVITY = MessageEndpoint(
    "antigravity", "Antigravity", _ONLINE, "sidecar", "antigravity_agentapi"
)
MESSAGE_ENDPOINTS = {spec.name: spec for spec in (CODEX, CLAUDE, ANTIGRAVITY)}
MANAGED_ENDPOINTS = tuple(
    name for name, spec in MESSAGE_ENDPOINTS.items()
    if spec.supports(EndpointCapability.MANAGED_INSTALL)
)

MANAGED_PARTS = ("service", *MANAGED_ENDPOINTS)
