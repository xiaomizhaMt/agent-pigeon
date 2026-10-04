"""Client membership observations, independent of working-directory heuristics."""

from dataclasses import dataclass, field

from .errors import ErrorCode, HubError


@dataclass(frozen=True)
class ClientProject:
    kind: str = "unknown"
    name: str | None = None
    project_id: str | None = None
    directory: str | None = None
    evidence: str = "unknown"
    desktop_id: str | None = None
    issue: str | None = "metadata_unavailable"
    # Opaque originCwd fingerprint; scratch paths may contain account identifiers.
    workspace_key: str | None = None
    display_directory: str | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        if self.kind not in ("project", "projectless", "unknown"):
            raise HubError(ErrorCode.INVALID_INPUT)
        if self.kind == "project":
            if not all((self.name, self.project_id, self.directory)):
                raise HubError(ErrorCode.INVALID_INPUT)
        elif any(
            value is not None
            for value in (self.name, self.project_id, self.directory, self.display_directory)
        ):
            raise HubError(ErrorCode.INVALID_INPUT)
        if self.kind != "unknown" and (self.issue is not None or self.evidence == "unknown"):
            raise HubError(ErrorCode.INVALID_INPUT)
        if self.workspace_key is not None and (
            self.kind == "unknown"
            or len(self.workspace_key) != 64
            or any(c not in "0123456789abcdef" for c in self.workspace_key)
        ):
            raise HubError(ErrorCode.INVALID_INPUT)


def matching_projects(left: ClientProject, right: ClientProject) -> bool:
    if left.kind == right.kind == "projectless":
        return True
    return left.kind == right.kind == "project" and left.name == right.name
