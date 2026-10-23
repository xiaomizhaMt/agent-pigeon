"""Host-observed human input, distinct from model claims and task-chain origins."""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class HumanEvent:
    message_id: str
    content_hash: str
    start: int
    end: int
    record_hash: str
    timestamp: str | None = None
    native_id: bool = True


@dataclass(frozen=True)
class HumanCursor:
    inode: int
    offset: int
    tail_hash: str
    turns: dict[str, dict[str, object]] = field(default_factory=dict)
    caught_up: bool = True
    # On a verified Codex log switch, copied history cannot replenish a live chain.
    not_before: str | None = None
