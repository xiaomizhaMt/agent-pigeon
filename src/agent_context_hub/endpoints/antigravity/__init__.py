"""Windows Antigravity Desktop. Only locally enrolled conversation IDs are readable."""

from collections.abc import Mapping

from agent_context_hub.domain.message_routes import RouteError


def caller_fields(meta: Mapping[str, object]) -> dict[str, object]:
    key = meta.get("antigravity.google/conversation_id")
    parent = meta.get("antigravity.google/parent_conversation_id")
    root = meta.get("antigravity.google/root_conversation_id")
    if not isinstance(key, str) or parent or root not in (None, "", key):
        raise RouteError("caller_identity_unverified")
    return {"conversation_id": key}
