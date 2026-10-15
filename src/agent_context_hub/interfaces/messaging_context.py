"""Mode B caller identity from native tool context, never ordinary model arguments."""

from collections.abc import Mapping
from typing import Any

from mcp.server.mcpserver import Context

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.messaging import CodexCaller


def caller_from_context(ctx: Context[None, Any], *, endpoint: str) -> CodexCaller:
    """endpoint is trusted server configuration, never an inspect/dispatch argument."""
    if endpoint != "codex":
        raise HubError(ErrorCode.CALLER_ENDPOINT_NOT_ALLOWED)
    try:
        meta = ctx.request_context.meta
    except AttributeError, LookupError, ValueError, RuntimeError:
        raise HubError(ErrorCode.CALLER_IDENTITY_UNVERIFIED) from None
    if not isinstance(meta, Mapping):
        raise HubError(ErrorCode.CALLER_IDENTITY_UNVERIFIED)
    data = meta.get("x-codex-turn-metadata")
    if not isinstance(data, Mapping):
        raise HubError(ErrorCode.CALLER_IDENTITY_UNVERIFIED)
    thread_id, turn_id = data.get("thread_id"), data.get("turn_id")
    if not isinstance(thread_id, str) or not isinstance(turn_id, str):
        raise HubError(ErrorCode.CALLER_IDENTITY_UNVERIFIED)
    # Ignore all other fields. Do not infer identity from PID, cwd or tool args.
    return CodexCaller(thread_id, turn_id)
