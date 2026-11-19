"""Claude's local JSONL discovery and per-owner tool-result boundaries."""

from collections.abc import Callable
from pathlib import Path

from agent_context_hub.adapters.claude import ClaudeRecords
from agent_context_hub.adapters.codex import is_context_delegation
from agent_context_hub.adapters.records import strict_json, text
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.models import SourceSession
from agent_context_hub.endpoints.shared.jsonl import Header


class ClaudeFiles:
    parser = ClaudeRecords()
    multiple_session_ids = True

    def default_roots(self, home: Path) -> tuple[Path, ...]:
        return (home / ".claude/projects",)

    def header(self, data: dict[str, object]) -> Header | None:
        kind = data.get("type")
        session_id = data.get("sessionId")
        if "type" not in data or kind == "session_meta" or not isinstance(session_id, str):
            return None
        cwd = text(data.get("cwd"))
        if kind == "custom-title":
            return Header(session_id, cwd, ("title", text(data.get("customTitle"))))
        if kind == "agent-name":
            return Header(session_id, cwd, ("agent_name", text(data.get("agentName"))))
        return Header(session_id, cwd)

    def tool_starts_turn(self, raw: bytes) -> bool:
        # v2 also recognizes imported delegation tool results in a Claude transcript.
        return is_context_delegation(strict_json(raw))

    def title(
        self,
        path: Path,
        session_id: str,
        observed: str | None,
        index_title: Callable[[Path, str], str | None],
    ) -> str | None:
        return observed

    def dependency_roots(
        self,
        source: SourceSession,
        session_id: str | None,
    ) -> tuple[Path, Path]:
        observed = source.session_ids or (source.identity.session_id,)
        owner = session_id or (observed[0] if len(observed) == 1 else None)
        if (
            not owner
            or owner not in observed
            or owner in (".", "..")
            or any(c in owner for c in "/\\:")
        ):
            raise HubError(ErrorCode.PATH_UNAVAILABLE)
        base = Path(source.source_locator).parent
        return base, base / owner / "tool-results"
