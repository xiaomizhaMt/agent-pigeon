from dataclasses import dataclass

MESSAGE_OPERATIONS = frozenset(("list_message_peers", "dispatch_task", "await_reply", "read_reply"))


@dataclass(frozen=True)
class ControlTicket:
    control_id: str
    transport: str
    operation: str
    arguments: dict[str, object]
    result: dict[str, object]
    issued_at: float
    command_variants: tuple[str, ...] = ()
    format_version: int = 1
    arguments_sha256: str | None = None
    result_sha256: str | None = None
    command_sha256: tuple[str, ...] = ()
    normalization_version: int = 1




@dataclass(frozen=True)
class ReadCopyEvidence:
    pair_id: str
    result_origin: str
    control_id: str
    source_key: str
    source_generation: str
    source_snapshot: str
    format_version: int = 1
