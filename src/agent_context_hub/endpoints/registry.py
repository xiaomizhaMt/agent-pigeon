"""Composition of trusted, explicitly registered source providers."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from agent_context_hub.application.core_ports import RecordProvider
from agent_context_hub.domain.endpoints import (
    ANTIGRAVITY,
    CLAUDE,
    CODEX,
    MESSAGE_ENDPOINTS,
    ContextSourceIdentity,
    EndpointDescription,
)
from agent_context_hub.domain.endpoints import EndpointCapability as Cap
from agent_context_hub.domain.errors import ErrorCode, HubError

from . import antigravity as ag
from . import codex
from .antigravity.reader import AntigravityRecords
from .claude import ClaudeFiles
from .codex import CodexFiles
from .shared.jsonl import JsonlFormat


@dataclass(frozen=True)
class Registration:
    description: EndpointDescription
    file_format: JsonlFormat | None = None
    record_provider: RecordProvider | None = None
    caller_fields: Callable[[Mapping[str, object]], dict[str, object]] | None = None

    def __post_init__(self) -> None:
        readers = int(self.file_format is not None) + int(self.record_provider is not None)
        if readers != int(self.description.supports(Cap.CONTEXT_READ)):
            raise HubError(ErrorCode.CONFIGURATION)


class EndpointRegistry:
    def __init__(self, *entries: Registration) -> None:
        self.entries = entries
        self._names = {entry.description.name: entry for entry in entries}
        if len(self._names) != len(entries):
            raise HubError(ErrorCode.CONFIGURATION)
        self.files = {
            entry.description.name: entry.file_format
            for entry in entries
            if entry.file_format is not None
        }

    def find(self, name: str) -> Registration | None:
        return self._names.get(name)

    def names(self, capability: Cap | None = None) -> tuple[str, ...]:
        return tuple(
            entry.description.name for entry in self.entries
            if capability is None or entry.description.supports(capability)
        )

    def hosts(self) -> tuple[str, ...]:
        return tuple(
            name for name in self.names(Cap.ORIGINATE_TASKS) if name in MESSAGE_ENDPOINTS
        )

    def catalog(self) -> list[dict[str, object]]:
        return [entry.description.document() for entry in self.entries]

    def file(self, name: str) -> JsonlFormat:
        try:
            return self.files[name]
        except KeyError:
            raise HubError(ErrorCode.UNSUPPORTED_FORMAT) from None

    def records(self, source: ContextSourceIdentity) -> RecordProvider:
        entry = self._names.get(source.endpoint)
        if entry is None or entry.record_provider is None:
            raise HubError(ErrorCode.ENDPOINT_CAPABILITY_MISSING)
        if not entry.record_provider.accepts_id(source.native_id):
            raise HubError(ErrorCode.INVALID_INPUT)
        return entry.record_provider


def builtins(*, antigravity: AntigravityRecords | None = None) -> EndpointRegistry:
    return EndpointRegistry(
        Registration(CODEX, file_format=CodexFiles(), caller_fields=codex.caller_fields),
        Registration(CLAUDE, file_format=ClaudeFiles()),
        Registration(
            ANTIGRAVITY, record_provider=antigravity or AntigravityRecords(()),
            caller_fields=ag.caller_fields,
        ),
    )
