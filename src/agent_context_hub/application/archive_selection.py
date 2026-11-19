"""Select a recent scope using only the boundaries supported by the stored representation."""

from dataclasses import dataclass

from agent_context_hub.domain.errors import ErrorCode, HubError


@dataclass(frozen=True)
class ContextSelection:
    start: int
    end: int
    representation: str
    selection_unit: str
    coverage_complete: bool
    limits: tuple[str, ...]


def select_recent(
    count: int,
    *,
    last_turns: int | None,
    prompts: tuple[int, ...] | None,
    representation: str,
    native_unit: str,
    coverage_complete: bool,
    limits: tuple[str, ...],
) -> ContextSelection:
    if (
        count < 0
        or last_turns is not None
        and (type(last_turns) is not int or not 1 <= last_turns <= 100)
    ):
        raise HubError(ErrorCode.INVALID_INPUT)
    if prompts is None:
        if last_turns is not None:
            raise HubError(ErrorCode.TURN_BOUNDARIES_UNAVAILABLE)
        start, unit = max(0, count - 10), native_unit
        limits = tuple(dict.fromkeys((*limits, "turn_boundaries_unavailable")))
    else:
        if any(p < 0 or p >= count for p in prompts) or tuple(sorted(set(prompts))) != prompts:
            raise HubError(ErrorCode.INVALID_INPUT)
        turns = 10 if last_turns is None else last_turns
        start, unit = (prompts[-turns] if len(prompts) > turns else 0), "turn"
    return ContextSelection(start, count, representation, unit, coverage_complete, limits)
