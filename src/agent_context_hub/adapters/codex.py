"""Observed rollout envelopes. Unknown records remain raw and block automatic interpretation."""

from agent_context_hub.domain.archive import BranchView, ContentPart, Dependency, RecordInfo
from agent_context_hub.domain.models import RecordKind as K

from .records import Interpretation, obj, text


def desktop_task_seed(payload: dict[str, object]) -> bool:
    """Observed Desktop-created task text, with an item id but no invocation link."""
    identifier = text(payload.get("id"))
    return (
        payload.get("type") == "function_call_output"
        and payload.get("namespace") == "codex_app"
        and payload.get("name") == "create_thread"
        and bool(identifier and identifier.strip())
        and "call_id" not in payload
        and isinstance(payload.get("output"), str)
    )


def is_context_delegation(value: dict[str, object]) -> bool:
    """Historical tool-result shape used as a context window boundary."""
    return obj(value.get("payload")).get("name") in ("peer_message", "send_message_to_thread")


class CodexRecords:
    def session_identifier(self, value: dict[str, object]) -> object:
        if value.get("type") == "session_meta":
            payload = obj(value.get("payload"))
            return payload.get("id", payload.get("session_id"))
        return value.get("sessionId")

    def interpret(self, value: dict[str, object], ordinal: int) -> Interpretation:
        kind = value.get("type")
        payload = obj(value.get("payload"))
        subtype = payload.get("type")
        parts: list[ContentPart] = []
        dependencies: list[Dependency] = []
        issues: list[str] = []
        notes: list[str] = []
        if kind == "response_item":
            if subtype == "message":
                role = payload.get("role")
                role_kind = {
                    "user": K.USER,
                    "assistant": K.ASSISTANT,
                    "system": K.CONFIGURATION,
                    "developer": K.CONFIGURATION,
                }.get(str(role), K.UNKNOWN)
                if payload.get("channel") == "analysis":
                    role_kind = K.THINKING
                content = payload.get("content")
                if isinstance(content, str):
                    parts.append(ContentPart(role_kind, "/payload/content"))
                elif isinstance(content, list):
                    for i, block in enumerate(content):
                        block = obj(block)
                        pointer = f"/payload/content/{i}"
                        block_type = block.get("type")
                        if block_type in ("input_text", "output_text", "text"):
                            parts.append(
                                ContentPart(
                                    role_kind if isinstance(block.get("text"), str) else K.UNKNOWN,
                                    pointer,
                                )
                            )
                        elif block_type == "input_image":
                            parts.append(ContentPart(role_kind, pointer))
                            url = text(block.get("image_url"))
                            if url and url.startswith("file://"):
                                dependencies.append(
                                    Dependency(ordinal, pointer + "/image_url", url)
                                )
                            elif not url or not url.startswith("data:"):
                                issues.append("external_image_unavailable")
                        else:
                            parts.append(ContentPart(K.UNKNOWN, pointer))
                else:
                    parts.append(ContentPart(K.UNKNOWN, "/payload/content"))
            elif subtype in ("function_call", "custom_tool_call"):
                parts.append(ContentPart(K.TOOL_CALL, "/payload", text(payload.get("call_id"))))
                if not text(payload.get("call_id")) or not text(payload.get("name")):
                    issues.append("incomplete_tool_call")
            elif subtype in ("function_call_output", "custom_tool_call_output"):
                parts.append(
                    ContentPart(K.TOOL_RESULT, "/payload/output", text(payload.get("call_id")))
                )
                if payload.get("truncated") is True:
                    issues.append("source_output_truncated")
                if desktop_task_seed(payload):
                    # Preserve the text and real item identity. Never synthesize call_id.
                    notes.append("codex_task_seed_call_unlinked")
                elif not text(payload.get("call_id")) or not isinstance(
                    payload.get("output"), (str, list)
                ):
                    issues.append("incomplete_tool_result")
            elif subtype == "reasoning":
                parts.append(ContentPart(K.THINKING, "/payload"))
            elif subtype == "additional_tools":
                parts.append(ContentPart(K.CONFIGURATION, "/payload"))
        elif kind == "compacted":
            # replacement_history/retained_context are preserved, never recounted as new work.
            parts.append(ContentPart(K.COMPACTION, "/payload"))
        elif kind in ("session_meta", "turn_context", "world_state"):
            parts.append(ContentPart(K.CONFIGURATION, "/payload"))
            if kind == "session_meta" and any(
                payload.get(k) for k in ("forked_from_id", "forked_from", "parent_thread_id")
            ):
                issues.append("fork_ancestry_unresolved")
        elif kind == "token_usage_record":
            parts.append(ContentPart(K.METADATA, "/payload"))
        elif kind == "event_msg":
            if subtype == "agent_reasoning":
                parts.append(ContentPart(K.THINKING, "/payload"))
            elif subtype in ("thread_rolled_back", "rollback"):
                parts.append(ContentPart(K.METADATA, "/payload"))
                issues.append("rollback_view_unresolved")
            elif subtype in {
                "task_started",
                "task_complete",
                "turn_aborted",
                "token_count",
                "item_completed",
                "thread_settings_applied",
                "user_message",
                "agent_message",
                "agent_reasoning",
                "context_compacted",
                "warning",
                "error",
                "exec_command_begin",
                "exec_command_end",
            }:
                # These are event/echo evidence, not an additional copy of response_item work.
                parts.append(ContentPart(K.METADATA, "/payload"))
                if subtype in ("user_message", "agent_message"):
                    issues.append("event_body_relationship_unresolved")
        if not parts:
            parts.append(ContentPart(K.UNKNOWN, ""))
        if any(p.kind == K.UNKNOWN for p in parts):
            issues.append("unsupported_record_semantics")
        return Interpretation(
            tuple(parts),
            text(payload.get("id")) if kind == "response_item" else None,
            timestamp=text(value.get("timestamp")),
            version=text(payload.get("cli_version")) if kind == "session_meta" else None,
            dependencies=tuple(dependencies),
            issues=tuple(issues),
            nonblocking_issues=tuple(notes),
        )

    def branches(self, records: tuple[RecordInfo, ...]) -> tuple[BranchView, ...]:
        # File order is available for inspection. It is not asserted to be the runtime active path.
        return (BranchView("timeline", tuple(r.ordinal for r in records), "archive_order"),)
