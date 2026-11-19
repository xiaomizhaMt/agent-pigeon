"""Claude JSONL with parent-linked branch candidates and narrowly recognized dependencies."""

import re
from dataclasses import replace

from agent_context_hub.domain.archive import BranchView, ContentPart, Dependency, RecordInfo
from agent_context_hub.domain.models import RecordKind as K

from .claude_branches import grouped_branches
from .records import Interpretation, obj, text

# Only recognized in native hook/tool-result fields, and only within the owning session's
# tool-results directory at the filesystem boundary. Never scan user/assistant prose for paths.
PERSISTED = re.compile(
    r"\A<persisted-output>\r?\nOutput too large \([^\r\n]*\)\. "
    r"Full output saved to: ([^\r\n]+)\r?\n\r?\nPreview [\s\S]*\r?\n</persisted-output>\s*\Z"
)


def dependency(value: object, ordinal: int, pointer: str) -> tuple[Dependency, ...]:
    if isinstance(value, str):
        match = PERSISTED.fullmatch(value)
        if match:
            return (Dependency(ordinal, pointer, match.group(1)),)
    if isinstance(value, list):
        return tuple(
            d
            for i, item in enumerate(value)
            if obj(item).get("type") == "text"
            for d in dependency(obj(item).get("text"), ordinal, f"{pointer}/{i}/text")
        )
    return ()


def instructions_snapshot(attachment: dict[str, object]) -> bool:
    """Recognize the observed configuration snapshot, never follow its file paths.

    An unfamiliar field or incomplete file entry stays unknown. File contents (including
    empty files) are archived verbatim, but are not ordinary transferable context.
    """
    files = attachment.get("files")
    return (
        set(attachment) == {"type", "files", "changed", "reason"}
        and attachment["type"] == "instructions"
        and type(attachment["changed"]) is bool
        and isinstance(attachment["reason"], str)
        and isinstance(files, list)
        and bool(files)
        and all(
            isinstance(item, dict)
            and set(item) == {"path", "type", "content"}
            and isinstance(item["path"], str)
            and bool(item["path"])
            and isinstance(item["type"], str)
            and bool(item["type"])
            and isinstance(item["content"], str)
            for item in files
        )
    )


class ClaudeRecords:
    def session_identifier(self, value: dict[str, object]) -> object:
        return value.get("sessionId")

    def interpret(self, value: dict[str, object], ordinal: int) -> Interpretation:
        kind = value.get("type")
        parts: list[ContentPart] = []
        dependencies: list[Dependency] = []
        issues: list[str] = []
        if value.get("isCompactSummary") is True or (
            kind == "system" and value.get("subtype") == "compact_boundary"
        ):
            parts.append(ContentPart(K.COMPACTION, ""))
        elif kind in ("user", "assistant"):
            message = obj(value.get("message"))
            content = message.get("content")
            normal = K.USER if kind == "user" else K.ASSISTANT
            if message.get("role") != kind:
                issues.append("message_role_mismatch")
            if isinstance(content, str):
                parts.append(ContentPart(normal, "/message/content"))
            elif isinstance(content, list):
                for i, block in enumerate(content):
                    block = obj(block)
                    pointer = f"/message/content/{i}"
                    block_type = block.get("type")
                    mapped = {
                        "text": normal,
                        "thinking": K.THINKING,
                        "redacted_thinking": K.THINKING,
                        "tool_use": K.TOOL_CALL,
                        "tool_result": K.TOOL_RESULT,
                        "image": normal,
                        "document": normal,
                    }.get(str(block_type), K.UNKNOWN)
                    call_id = text(block.get("tool_use_id", block.get("id")))
                    if block_type == "text" and not isinstance(block.get("text"), str):
                        mapped = K.UNKNOWN
                    parts.append(ContentPart(mapped, pointer, call_id))
                    if block_type == "tool_result":
                        dependencies.extend(
                            dependency(block.get("content"), ordinal, pointer + "/content")
                        )
                        if block.get("truncated") is True:
                            issues.append("source_output_truncated")
                    if (
                        block_type in ("image", "document")
                        and obj(block.get("source")).get("type") != "base64"
                    ):
                        issues.append("external_attachment_unavailable")
            else:
                parts.append(ContentPart(K.UNKNOWN, "/message/content"))
            if "toolUseResult" in value:
                parts.append(ContentPart(K.TOOL_RESULT, "/toolUseResult"))
                issues.append("tool_result_representation_unresolved")
        elif kind == "attachment":
            attachment = obj(value.get("attachment"))
            attachment_type = attachment.get("type")
            if attachment_type == "hook_additional_context":
                parts.append(ContentPart(K.CONFIGURATION, "/attachment"))
                content = attachment.get("content")
                if isinstance(content, list):
                    for i, body in enumerate(content):
                        dependencies.extend(dependency(body, ordinal, f"/attachment/content/{i}"))
            elif (
                attachment_type == "instructions"
                and instructions_snapshot(attachment)
                and ("truncated" not in value or value["truncated"] is False)
            ):
                parts.append(ContentPart(K.CONFIGURATION, "/attachment"))
            elif attachment_type in {
                "environment",
                "model",
                "total_tokens_reminder",
                "session_context",
                "date",
                "prompt_snapshot",
                "deferred_tools_delta",
                "deferred_tools_record",
                "agent_listing_delta",
                "mcp_instructions_delta",
                "skill_listing",
                "auto_mode",
                "remote_session_change",
                "silent_turn_reminder",
            }:
                parts.append(ContentPart(K.CONFIGURATION, "/attachment"))
            elif attachment_type == "queued_command":
                parts.append(ContentPart(K.BLOCKED_INPUT, "/attachment"))
            # Other attachment forms remain unknown, including unverified path-shaped fields.
        elif kind == "queue-operation":
            parts.append(ContentPart(K.BLOCKED_INPUT, ""))
        elif kind == "system":
            if value.get("preventContinuation") is True:
                parts.append(ContentPart(K.BLOCKED_INPUT, ""))
            elif value.get("subtype") in ("turn_duration", "stop_hook_summary"):
                parts.append(ContentPart(K.METADATA, ""))
            else:
                parts.append(ContentPart(K.UNKNOWN, ""))
        elif kind in {
            "custom-title",
            "summary",
            "agent-name",
            "ai-title",
            "last-prompt",
            "cost-state",
            "mode",
            "atis-latch",
            "file-history-snapshot",
            "file-history-delta",
            "bridge-session",
        }:
            parts.append(ContentPart(K.METADATA, ""))
        if not parts:
            parts.append(ContentPart(K.UNKNOWN, ""))
        if any(p.kind == K.UNKNOWN for p in parts):
            issues.append("unsupported_record_semantics")
        if "isSidechain" in value and type(value["isSidechain"]) is not bool:
            issues.append("invalid_sidechain_flag")
        parent_id = text(value.get("parentUuid"))
        parent_relation = "parent"
        if (
            kind == "system"
            and value.get("subtype") == "compact_boundary"
            and value.get("parentUuid") is None
        ):
            logical = text(value.get("logicalParentUuid"))
            if logical:
                parent_id = logical
                parent_relation = "compaction"
            elif ordinal > 1:
                issues.append("compaction_parent_unresolved")
        session_id = text(value.get("sessionId"))
        message = obj(value.get("message"))
        return Interpretation(
            tuple(parts),
            text(value.get("uuid")),
            parent_id,
            value.get("isSidechain") is True,
            text(value.get("timestamp")),
            text(value.get("version")),
            tuple(replace(d, session_id=session_id) for d in dependencies),
            tuple(issues),
            session_id,
            text(message.get("id")),
            text(message.get("role")),
            parent_relation,
        )

    def branches(self, records: tuple[RecordInfo, ...]) -> tuple[BranchView, ...]:
        return grouped_branches(records)
