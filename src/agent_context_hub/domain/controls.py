from dataclasses import dataclass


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


@dataclass(frozen=True)
class ControlCandidate:
    control_id: str
    transport: str
    operation: str
    arguments: dict[str, object]
    result: dict[str, object]
    call_origin: str
    result_origin: str
    command: str | None = None
