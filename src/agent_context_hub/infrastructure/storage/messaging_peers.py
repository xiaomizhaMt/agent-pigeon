import json
from dataclasses import asdict, replace

from pydantic import TypeAdapter

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.messaging import MessageBinding
from agent_context_hub.domain.messaging_peers import MemberApproval

from .sqlite import SqliteState
from .sync_codec import decode

MEMBER = TypeAdapter(MemberApproval)
BINDING = TypeAdapter(MessageBinding)


def encoded(value: MemberApproval | MessageBinding) -> str:
    return json.dumps(asdict(value), ensure_ascii=False, allow_nan=False)


class SqliteMessagingPeers:
    """Only panel decisions persist. No leases, process secrets, tasks or native writes."""

    def __init__(self, state: SqliteState) -> None:
        self.state = state

    async def members(self) -> tuple[MemberApproval, ...]:
        return await self.state._run(
            lambda: tuple(
                decode(MEMBER, r[0])
                for r in self.state._db().execute(
                    "SELECT payload FROM messaging_members ORDER BY rowid"
                )
            )
        )

    async def bindings(self) -> tuple[MessageBinding, ...]:
        return await self.state._run(self._bindings)

    def _bindings(self) -> tuple[MessageBinding, ...]:
        return tuple(
            decode(BINDING, r[0])
            for r in self.state._db().execute(
                "SELECT payload FROM messaging_bindings ORDER BY rowid"
            )
        )

    async def get(self, binding_id: str) -> MessageBinding:
        found = next((b for b in await self.bindings() if b.binding_id == binding_id), None)
        if found is None:
            raise HubError(ErrorCode.NOT_FOUND)
        return found

    async def save_member(self, value: MemberApproval, previous_revision: int) -> None:
        def write() -> None:
            db = self.state._db()
            row = db.execute(
                "SELECT member_id,revision FROM messaging_members WHERE actor_key=?",
                (value.peer.key,),
            ).fetchone()
            if (
                row is None
                and previous_revision != 0
                or row is not None
                and row != (value.member_id, previous_revision)
                or value.revision != previous_revision + 1
            ):
                raise HubError(ErrorCode.STALE_DECISION)
            db.execute(
                "INSERT INTO messaging_members VALUES(?,?,?,?) "
                "ON CONFLICT(member_id) DO UPDATE SET "
                "revision=excluded.revision,payload=excluded.payload",
                (value.member_id, value.peer.key, value.revision, encoded(value)),
            )
            for binding in self._bindings():
                if (
                    value.peer.endpoint == "codex"
                    and binding.codex_thread_id == value.peer.actor_id
                    or value.peer.endpoint == "claude"
                    and binding.claude_desktop_id == value.peer.actor_id
                ):
                    disabled = replace(
                        binding,
                        enabled=False,
                        revision=binding.revision + 1,
                        panel_decision_id=value.decision_id,
                    )
                    db.execute(
                        "UPDATE messaging_bindings SET revision=?,payload=? WHERE binding_id=?",
                        (disabled.revision, encoded(disabled), disabled.binding_id),
                    )

        await self.state._run(lambda: self.state._transaction(self.state._view().generation, write))

    async def save_binding(self, value: MessageBinding, previous_revision: int) -> None:
        def write() -> None:
            db = self.state._db()
            row = db.execute(
                "SELECT binding_id,revision FROM messaging_bindings "
                "WHERE codex_thread_id=? AND claude_desktop_id=?",
                (value.codex_thread_id, value.claude_desktop_id),
            ).fetchone()
            if (
                row is None
                and previous_revision != 0
                or row is not None
                and row != (value.binding_id, previous_revision)
                or value.revision != previous_revision + 1
            ):
                raise HubError(ErrorCode.STALE_DECISION)
            db.execute(
                "INSERT INTO messaging_bindings VALUES(?,?,?,?,?) "
                "ON CONFLICT(binding_id) DO UPDATE SET "
                "revision=excluded.revision,payload=excluded.payload",
                (
                    value.binding_id,
                    value.codex_thread_id,
                    value.claude_desktop_id,
                    value.revision,
                    encoded(value),
                ),
            )

        await self.state._run(lambda: self.state._transaction(self.state._view().generation, write))
