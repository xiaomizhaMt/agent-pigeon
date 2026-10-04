import json
from dataclasses import asdict

from pydantic import TypeAdapter, ValidationError

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.gating import ExcludedCandidate, GateProject, PeerTitles
from agent_context_hub.domain.models import ProjectKey
from agent_context_hub.domain.sync import Delivery, NativeReceipt, Pair

PAIR = TypeAdapter(Pair)
DELIVERY = TypeAdapter(Delivery)
RECEIPT = TypeAdapter(NativeReceipt)


def encode(value: Pair | Delivery | NativeReceipt) -> str:
    return json.dumps(asdict(value), ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def decode[T](adapter: TypeAdapter[T], raw: str) -> T:
    try:
        result = adapter.validate_json(raw, strict=True, extra="forbid")
        if isinstance(result, Pair) and result.format_version not in (1, 2, 3, 4):
            raise ValueError("unknown_version")
        if isinstance(result, Delivery) and result.format_version not in (1, 2):
            raise ValueError("unknown_version")
        if isinstance(result, Delivery) and result.transform_version not in (1, 2):
            raise ValueError("unknown_transform")
        return result
    except (ValidationError, ValueError, TypeError, HubError) as exc:
        raise HubError(ErrorCode.STORAGE_CORRUPT) from exc


def gate_projects(pairs: tuple[Pair, ...]) -> tuple[GateProject, ...]:
    projects: dict[ProjectKey, GateProject] = {}
    for pair in pairs:
        for workdir in dict.fromkeys((pair.left.workdir, pair.right.workdir)):
            old = projects.get(workdir, GateProject(workdir))
            projects[workdir] = GateProject(
                workdir,
                old.related
                if pair.state == "rejected"
                else tuple(dict.fromkeys((*old.related, pair.left.identity, pair.right.identity))),
                (
                    *old.peers,
                    PeerTitles(pair.left.identity.endpoint, (pair.title,), pair.left.identity),
                    PeerTitles(pair.right.identity.endpoint, (pair.title,), pair.right.identity),
                ),
                False,
                (
                    *old.excluded,
                    *(
                        (ExcludedCandidate(pair.left.identity, pair.right.identity, pair.title),)
                        if pair.state == "rejected"
                        else ()
                    ),
                ),
            )
    return tuple(projects.values())
