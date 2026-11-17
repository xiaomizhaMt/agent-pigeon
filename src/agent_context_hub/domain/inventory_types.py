"""Minimal metadata facts shared by online classification and the offline index."""

from dataclasses import dataclass
from enum import StrEnum

from .errors import ErrorCode, HubError
from .models import NativeIdentity, ProjectKey
from .projects import ClientProject


class TitleState(StrEnum):
    KNOWN = "known"
    UNNAMED = "unnamed"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class HookScope:
    scope_id: str
    endpoint: str
    project: ProjectKey
    identities: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if (
            not self.scope_id
            or len(self.scope_id) > 128
            or self.endpoint not in ("codex", "claude")
            or not self.project
            or any(not value or len(value) > 512 for value in self.identities)
        ):
            raise HubError(ErrorCode.INVALID_INPUT)




@dataclass(frozen=True)
class InventoryMember:
    identity: NativeIdentity | None
    title: str | None
    title_state: TitleState
    project: ClientProject
    endpoint_hint: str | None = None
    actor_id: str | None = None
    identity_issue: str | None = None
    fields_trusted: bool = True

    @property
    def endpoint(self) -> str:
        return self.identity.endpoint if self.identity else self.endpoint_hint or "unknown"

    @property
    def actor(self) -> str | None:
        if self.actor_id is not None:
            return self.actor_id
        if self.endpoint == "claude":
            return self.project.desktop_id
        return self.identity.session_id if self.identity else None


@dataclass(frozen=True)
class InventoryCoverage:
    endpoint: str
    # Empty means the whole endpoint was enumerated; otherwise only these actors.
    identities: tuple[str, ...] = ()
    complete: bool = False
    issues: tuple[str, ...] = ()


@dataclass(frozen=True)
class InventoryRead:
    members: tuple[InventoryMember, ...]
    complete: bool
    issues: tuple[str, ...] = ()
    coverage: tuple[InventoryCoverage, ...] = ()
    format_version: int = 1






def inventory_scope(project: ClientProject) -> ProjectKey | None:
    if project.kind == "project" and project.directory is not None:
        return ProjectKey("client-folder:" + project.directory)
    if project.kind == "projectless":
        return ProjectKey("client-projectless")
    return None


