"""Explicitly bounded live-acceptance scope, separate from production qualification."""

from dataclasses import dataclass

from .errors import ErrorCode, HubError
from .messaging import digest, identifier, native_uuid


@dataclass(frozen=True)
class AcceptanceCase:
    request_key: str
    task_body: str
    task_sha256: str

    def __post_init__(self) -> None:
        if (
            not identifier(self.request_key, 128)
            or not identifier(self.task_body, 4096)
            or not digest(self.task_sha256)
        ):
            raise HubError(ErrorCode.CONFIGURATION)


@dataclass(frozen=True)
class MessageAcceptance:
    format: str
    run_id: str
    store: str
    activation_file: str
    sender_thread_id: str
    unbound_thread_id: str
    receiver_desktop_id: str
    receiver_native_id: str
    sender_project_id: str
    receiver_project_id: str
    claude_versions: tuple[str, str, str]
    expected_permission_mode: str
    cases: tuple[AcceptanceCase, ...]
    max_window_seconds: int = 1800
    completion_profile: str = "registry_idle_candidate"

    def __post_init__(self) -> None:
        if (
            self.format != "ach.b14.acceptance/1"
            or not identifier(self.run_id, 128)
            or not all(
                native_uuid(v)
                for v in (self.sender_thread_id, self.unbound_thread_id, self.receiver_native_id)
            )
            or self.sender_thread_id == self.unbound_thread_id
            or not native_uuid(self.receiver_desktop_id, desktop=True)
            or not all(identifier(v, 32767) for v in (self.store, self.activation_file))
            or not all(identifier(v) for v in (self.sender_project_id, self.receiver_project_id))
            or len(self.claude_versions) != 3
            or any(not identifier(v, 80) for v in self.claude_versions)
            or not identifier(self.expected_permission_mode, 80)
            or len(self.cases) != 2
            or len({v.request_key for v in self.cases}) != 2
            or self.completion_profile != "registry_idle_candidate"
            or type(self.max_window_seconds) is not int
            or not 60 <= self.max_window_seconds <= 3600
        ):
            raise HubError(ErrorCode.CONFIGURATION)
