"""Fixed categories and bounded error fingerprints; never retain native error text."""

import hashlib
import re

from agent_context_hub.domain.message_routes import RouteError

METHODS = frozenset({
    "initialize", "thread-owner-discovery", "thread-follower-start-turn",
    "thread-follower-steer-turn", "thread-follower-read-model-settings",
})
CATEGORIES = frozenset({
    "thread_not_owner", "no_client_found", "client_disconnected", "cannot_handle_request",
    "unconfirmed_submission", "not_streaming", "conversation_missing", "thread_mismatch",
    "missing_permissions", "inactive_turn", "native_missing_field", "rpc_invalid_params",
    "rpc_internal_error", "no_handler", "non_error_thrown", "server_closed",
    "thread_access_denied", "unclassified",
})
EXACT = {
    "Please continue this conversation on the window where it was started.": "thread_not_owner",
    "no-client-found": "no_client_found",
    "client-disconnected": "client_disconnected",
    "client-cannot-handle-request": "cannot_handle_request",
    "An earlier turn submission is not yet confirmed": "unconfirmed_submission",
    "Missing permission settings for the next turn": "missing_permissions",
    "Turn request thread does not match the conversation": "thread_mismatch",
    "no active turn to steer": "inactive_turn",
    "no-handler-for-request": "no_handler",
    "error-handling-request": "non_error_thrown",
    "server-closed": "server_closed",
    "thread access denied": "thread_access_denied",
}
FINGERPRINT_KIND = "normalized-sha256-16/v1"
UUID_PATTERN = re.compile(
    r"(?<![0-9a-f])[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?![0-9a-f])",
    re.IGNORECASE,
)


def rejection_fingerprint(error: object) -> str | None:
    """A short, stable comparison hint, never evidence that two requests are equivalent."""
    value = error.get("message") if isinstance(error, dict) else error
    if not isinstance(value, str) or not 0 < len(value) <= 200:
        return None
    value = value.removeprefix("Error: ").removeprefix("TypeError: ")
    value = UUID_PATTERN.sub("<uuid>", value)
    value = re.sub(r"\d+", "<n>", value)
    value = " ".join(value.split())
    if not value:
        return None
    try:
        raw = (FINGERPRINT_KIND + "\0" + value).encode("utf-8")
    except UnicodeError:
        return None
    return hashlib.sha256(raw).hexdigest()[:16]


def rejection_category(error: object) -> str:
    value = error
    if isinstance(error, dict):
        code = error.get("code")
        if type(code) is int and code in (-32602, -32603):
            return "rpc_invalid_params" if code == -32602 else "rpc_internal_error"
        value = error.get("message")
    if not isinstance(value, str) or len(value) > 8192:
        return "unclassified"
    value = value.removeprefix("Error: ").removeprefix("TypeError: ")
    if value in EXACT:
        return EXACT[value]
    if value.startswith(("Cannot read properties of undefined", "Cannot read properties of null")):
        return "native_missing_field"
    if value.startswith("Conversation ") and value.endswith(" is not being streamed."):
        return "not_streaming"
    if value.startswith("Conversation state for ") and value.endswith(" not found"):
        return "conversation_missing"
    return "unclassified"


def safe_rejection(value: object) -> dict[str, str] | None:
    if not isinstance(value, dict):
        return None
    method, category = value.get("method"), value.get("category")
    if not isinstance(method, str) or method not in METHODS:
        return None
    if not isinstance(category, str) or category not in CATEGORIES:
        return None
    result = {"method": method, "category": category}
    fingerprint = value.get("fingerprint")
    if (
        category == "unclassified" and value.get("fingerprint_kind") == FINGERPRINT_KIND
        and isinstance(fingerprint, str) and re.fullmatch(r"[0-9a-f]{16}", fingerprint)
    ):
        result.update(fingerprint=fingerprint, fingerprint_kind=FINGERPRINT_KIND)
    return result


class NativeRejection(RouteError):
    def __init__(self, code: str, method: str, error: object) -> None:
        super().__init__(code)
        self.diagnostic = {"method": method, "category": rejection_category(error)}
        if self.diagnostic["category"] == "unclassified":
            fingerprint = rejection_fingerprint(error)
            if fingerprint is not None:
                self.diagnostic.update(fingerprint=fingerprint, fingerprint_kind=FINGERPRINT_KIND)
