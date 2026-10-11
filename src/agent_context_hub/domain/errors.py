from enum import StrEnum


class ErrorCode(StrEnum):
    DRAFT_NOT_FOUND = "draft_not_found"
    LEGACY_PAIR_UNRESOLVED = "legacy_pair_unresolved"
    LEGACY_PAIR_RETIRED = "legacy_pair_retired"
    LEGACY_COPY_UNRESOLVED = "legacy_copy_unresolved"
    INVALID_INPUT = "invalid_input"
    CONFIGURATION = "configuration"
    PATH_UNAVAILABLE = "path_unavailable"
    PATH_TOO_LONG = "path_too_long"
    STORE_IN_GIT = "store_in_git_worktree"
    SOURCE_UNSTABLE = "source_unstable"
    UNSUPPORTED_FORMAT = "unsupported_format"
    AMBIGUOUS_BRANCH = "ambiguous_branch"
    TARGET_BUSY = "target_busy"
    CAPACITY_CONFIRMATION = "capacity_confirmation"
    HISTORY_CONFIRMATION = "history_confirmation"
    INHERITANCE_UNRESOLVED = "inheritance_unresolved"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    DELIVERY_UNKNOWN = "delivery_unknown"
    STORAGE_CORRUPT = "storage_corrupt"
    STORAGE_UNAVAILABLE = "storage_unavailable"
    INDEX_UNAVAILABLE = "index_unavailable"
    CANDIDATE_UNVERIFIED = "candidate_unverified"
    CODEX_INVENTORY_UNAVAILABLE = "codex_inventory_unavailable"
    CLAUDE_INVENTORY_UNAVAILABLE = "claude_inventory_unavailable"
    INVENTORY_TIMEOUT = "inventory_timeout"
    NATIVE_TRIGGER_TIMEOUT = "native_trigger_timeout"
    NATIVE_TRIGGER_BUSY = "native_trigger_busy"
    TITLE_UNKNOWN = "title_unknown"
    STALE_DECISION = "stale_decision"
    NOT_FOUND = "not_found"
    ALREADY_RUNNING = "already_running"
    SERVICE_UNAVAILABLE = "service_unavailable"
    AUTHENTICATION = "authentication"
    PAIRING_REQUIRED = "pairing_required"
    TARGET_CHANGED = "target_changed"
    DIVERGED = "independent_work_on_both_sides"
    ALREADY_CONFIRMED = "already_confirmed"
    RUNTIME_IDENTITY_REQUIRED = "runtime_identity_required"
    RUNTIME_IDENTITY_CHANGED = "runtime_identity_changed"
    RUNTIME_IDENTITY_UNVERIFIED = "runtime_identity_unverified"
    PROJECT_UNKNOWN = "client_project_unknown"
    PROJECT_MISMATCH = "client_project_mismatch"
    PROJECT_AMBIGUOUS = "client_project_ambiguous"
    PROJECT_CHANGED = "client_project_changed"
    PROJECT_DIRECTORY_CONFIRMATION = "project_directory_confirmation"


class HubError(Exception):
    """A stable, safe error code; never include input bodies in this exception."""

    def __init__(self, code: ErrorCode) -> None:
        self.code = code
        super().__init__(code.value)
