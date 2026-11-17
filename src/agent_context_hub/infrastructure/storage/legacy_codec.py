
from pydantic import TypeAdapter

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.legacy_types import GuardAssociation

from .sync_codec import decode

ASSOCIATION = TypeAdapter(GuardAssociation)


def association(raw: str) -> GuardAssociation:
    value = decode(ASSOCIATION, raw)
    if value.format_version != 1 or value.revision < 1:
        raise HubError(ErrorCode.STORAGE_CORRUPT)
    return value


