"""Codex's local JSONL discovery and attachment boundaries."""

from collections.abc import Callable, Mapping
from pathlib import Path

from agent_context_hub.adapters.codex import CodexRecords, is_context_delegation
from agent_context_hub.adapters.records import obj, strict_json, text
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.message_routes import RouteError
from agent_context_hub.domain.models import SourceSession
from agent_context_hub.endpoints.shared.jsonl import Header


class CodexFiles:
    parser = CodexRecords()
    multiple_session_ids = False

    def default_roots(self, home: Path) -> tuple[Path, ...]:
        return home / ".codex/sessions", home / ".codex/archived_sessions"

    def header(self, data: dict[str, object]) -> Header | None:
        if data.get("type") != "session_meta":
            return None
        payload = obj(data.get("payload"))
        session_id = text(payload.get("id", payload.get("session_id")))
        if not session_id:
            return None
        return Header(session_id, cwd=text(payload.get("cwd")))

    def tool_starts_turn(self, raw: bytes) -> bool:
        return is_context_delegation(strict_json(raw))

    def title(
        self,
        path: Path,
        session_id: str,
        observed: str | None,
        index_title: Callable[[Path, str], str | None],
    ) -> str | None:
        for parent in path.parents:
            if parent.name in ("sessions", "archived_sessions"):
                return index_title(parent.parent / "session_index.jsonl", session_id)
        return observed

    def dependency_roots(
        self,
        source: SourceSession,
        session_id: str | None,
    ) -> tuple[Path, Path]:
        for parent in Path(source.source_locator).parents:
            if parent.name in ("sessions", "archived_sessions"):
                return parent.parent, parent.parent / "attachments"
        raise HubError(ErrorCode.PATH_UNAVAILABLE)


def caller_fields(meta: Mapping[str, object]) -> dict[str, object]:
    value = meta.get("x-codex-turn-metadata")
    if not isinstance(value, Mapping):
        raise RouteError("caller_identity_unverified")
    thread, turn = value.get("thread_id"), value.get("turn_id")
    if not isinstance(thread, str) or not isinstance(turn, str):
        raise RouteError("caller_identity_unverified")
    return {"thread_id": thread, "turn_id": turn}
