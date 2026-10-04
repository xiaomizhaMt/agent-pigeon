"""Versioned, conservative interpretation of observed Windows client metadata."""

import hashlib
import ntpath
import re

from agent_context_hub.domain.projects import ClientProject
from agent_context_hub.infrastructure.runtime.json_fields import JsonField

_CLAUDE_MSIX = re.compile(
    r"^(.*\\appdata)\\local\\packages\\claude_[^\\]+\\localcache\\roaming\\claude(\\.*)?$"
)


def logical_claude_path(path: str) -> str:
    """Normalize the observed MSIX alias by string only, never add a read root."""
    match = _CLAUDE_MSIX.fullmatch(path)
    if match is None:
        return path
    return match[1] + r"\roaming\claude" + (match[2] or "")


def workspace_key(origin: str) -> str:
    return hashlib.sha256(("ach.claude-workspace/1\0" + origin).encode("utf-8")).hexdigest()


def windows_directory(value: object) -> str | None:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 32767
        or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value)
    ):
        return None
    path = value.replace("/", "\\")
    if path.casefold().startswith("\\\\?\\unc\\"):
        path = "\\\\" + path[8:]
    elif path.startswith("\\\\?\\"):
        path = path[4:]
    if path.startswith(("\\\\.\\", "\\??\\")):
        return None
    drive, tail = ntpath.splitdrive(path)
    if not drive or not tail.startswith("\\") or ".." in tail.split("\\"):
        return None
    if ":" in tail or (not drive.startswith("\\\\") and not (len(drive) == 2 and drive[1] == ":")):
        return None
    return ntpath.normcase(ntpath.normpath(path))


def unknown(issue: str = "metadata_unavailable") -> ClientProject:
    return ClientProject(issue=issue)


def _inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("\\") + "\\")


def codex_project(data: JsonField, session_id: str) -> ClientProject:
    assignments = data.child("thread-project-assignments")
    outside = data.child("projectless-thread-ids")
    projects = data.child("local-projects")
    if assignments is None or outside is None or projects is None:
        return unknown()
    host_map = data.child("thread-project-membership-host-ids")
    host = host_map.get(session_id) if host_map is not None else None
    if host not in (None, "local"):
        return unknown("nonlocal_source")
    assignment = assignments.child(session_id)
    projectless = any(i.value() == session_id for i in outside.items())
    if projectless:
        if assignment is not None:
            return unknown("conflicting_membership")
        return ClientProject("projectless", evidence="codex-desktop/1", issue=None)
    if assignment is None:
        return unknown()
    if assignment.get("projectKind") != "local":
        return unknown("nonlocal_source")
    project_id = assignment.get("projectId")
    if not isinstance(project_id, str) or not project_id or len(project_id) > 512:
        return unknown()
    project = projects.child(project_id)
    if project is None or project.get("id") != project_id:
        return unknown()
    name = project.get("name")
    roots = project.child("rootPaths")
    if (
        not isinstance(name, str)
        or not name.strip()
        or len(name) > 512
        or roots is None
        or any(0xD800 <= ord(c) <= 0xDFFF for c in name)
    ):
        return unknown()
    entries = roots.items()
    if len(entries) != 1:
        return unknown("multiple_project_roots")
    raw_directory = entries[0].value()
    directory = windows_directory(raw_directory)
    if directory is None:
        return unknown("unsupported_project_path")
    return ClientProject(
        "project",
        name.strip(),
        project_id,
        directory,
        "codex-desktop/1",
        issue=None,
        display_directory=str(raw_directory),
    )


def claude_project(
    data: JsonField,
    *,
    desktop_id: str,
    session_id: str,
    scratch_roots: tuple[str, ...],
) -> ClientProject:
    if (
        data.get("sessionId") != desktop_id
        or data.get("cliSessionId") != session_id
        or not desktop_id.startswith("local_")
        or (data.child("isRemote") is not None and data.get("isRemote") is not False)
    ):
        return unknown("identity_or_location_unverified")
    raw_directory = data.get("originCwd")
    origin = windows_directory(raw_directory)
    cwd = windows_directory(data.get("cwd"))
    if origin is None or cwd != origin:
        return unknown("workspace_metadata_conflict")
    # Native log cwd is an observation of shell activity, not client membership.
    # Only the supported desktop workspace fields decide the stable origin.
    scratch_origin = logical_claude_path(origin)
    scratch_roots = tuple(logical_claude_path(root) for root in scratch_roots)
    scratch = any(_inside(scratch_origin, root) for root in scratch_roots)
    offer = data.child("scratchOfferFolder")
    recents_present = data.child("scratchPromptRecents") is not None
    anchors = data.child("gitAnchors")
    realpath = data.child("gitAnchorsFolderRealpath")
    if scratch:
        if (
            offer is not None
            and offer.value() is False
            and recents_present
            and anchors is None
            and realpath is not None
            and (real := windows_directory(realpath.value())) is not None
            and (real := logical_claude_path(real))
            and any(
                _inside(real, root)
                and any(
                    _inside(scratch_origin, other)
                    and ntpath.relpath(real, root) == ntpath.relpath(scratch_origin, other)
                    for other in scratch_roots
                )
                for root in scratch_roots
            )
        ):
            return ClientProject(
                "projectless",
                evidence="claude-scratch/2",
                desktop_id=desktop_id,
                issue=None,
                workspace_key=workspace_key(scratch_origin),
            )
        return unknown("scratch_metadata_conflict")
    if offer is not None or recents_present:
        return unknown("scratch_metadata_conflict")
    if anchors is not None:
        entries = anchors.items()
        if len(entries) != 1 or windows_directory(entries[0].get("gitRoot")) != origin:
            return unknown("git_root_mismatch")
        if realpath is not None and windows_directory(realpath.value()) != origin:
            return unknown("workspace_metadata_conflict")
    elif realpath is None or windows_directory(realpath.value()) != origin:
        return unknown("folder_evidence_missing")
    # Preserve the selected directory's spelling for the label; canonical paths are lowercase.
    assert isinstance(raw_directory, str)
    name = ntpath.basename(ntpath.normpath(raw_directory.replace("/", "\\")))
    if not name.strip() or len(name) > 512:
        return unknown("folder_name_unavailable")
    return ClientProject(
        "project",
        name.strip(),
        origin,
        origin,
        "claude-folder/2",
        desktop_id,
        None,
        workspace_key=workspace_key(origin),
        display_directory=raw_directory,
    )
