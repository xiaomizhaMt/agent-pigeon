
from pydantic import TypeAdapter, ValidationError

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.sync import Delivery, NativeReceipt, Pair

PAIR = TypeAdapter(Pair)
DELIVERY = TypeAdapter(Delivery)
RECEIPT = TypeAdapter(NativeReceipt)




def decode[T](adapter: TypeAdapter[T], raw: str) -> T:
    try:
        result = adapter.validate_json(raw, strict=True, extra="forbid")
        if isinstance(result, Pair) and result.format_version not in (1, 2, 3, 4, 5, 6, 7, 8):
            raise ValueError("unknown_version")
        if isinstance(result, Pair) and (
            (result.state == "retired") != (result.retirement is not None)
            or result.format_version < 8
            and bool(result.predecessors or result.successor_issues or result.retirement)
        ):
            raise ValueError("retirement_format")
        if isinstance(result, Delivery) and result.format_version not in (1, 2, 3, 4, 5):
            raise ValueError("unknown_version")
        if (
            isinstance(result, Delivery)
            and result.status == "cancelled"
            and result.format_version < 5
        ):
            raise ValueError("cancellation_format")
        if isinstance(result, Delivery) and result.transform_version not in (1, 2):
            raise ValueError("unknown_transform")
        return result
    except (ValidationError, ValueError, TypeError, HubError) as exc:
        raise HubError(ErrorCode.STORAGE_CORRUPT) from exc


