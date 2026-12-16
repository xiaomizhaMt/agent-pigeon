"""Decode historical review requests using the shared strict JSON readers."""

from agent_context_hub.domain.models import ProjectKey, RequestId, RequestState, ReviewRequest

from .values import identity, integer, mapping, number, sequence, string


def review_request(value: object) -> ReviewRequest:
    data = mapping(value)
    choice = data.get("choice")
    decided = data.get("decided_at")
    return ReviewRequest(
        RequestId(string(data["request_id"])),
        ProjectKey(string(data["project"])),
        string(data["title"]),
        string(data["detail"]),
        tuple(identity(item) for item in sequence(data["subjects"])),
        number(data["created_at"]),
        integer(data["revision"]),
        RequestState(string(data["state"])),
        None if choice is None else string(choice),
        None if decided is None else number(decided),
    )
