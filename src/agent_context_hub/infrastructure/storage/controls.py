import json
from dataclasses import asdict

from pydantic import TypeAdapter

from agent_context_hub.domain.controls import ControlTicket
from agent_context_hub.domain.errors import ErrorCode, HubError

from .sqlite import SqliteState
from .sync_codec import decode

TICKET = TypeAdapter(ControlTicket)


class SqliteControls:
    def __init__(self, state: SqliteState) -> None:
        self.state = state

    async def save(self, ticket: ControlTicket) -> None:
        def write() -> None:
            self.state._db().execute(
                "INSERT INTO bridge_controls VALUES(?,?)",
                (
                    ticket.control_id,
                    json.dumps(asdict(ticket), ensure_ascii=False, allow_nan=False),
                ),
            )

        await self.state._run(lambda: self.state._transaction(self.state._view().generation, write))

    async def get(self, control_id: str) -> ControlTicket | None:
        def read() -> ControlTicket | None:
            row = (
                self.state._db()
                .execute("SELECT payload FROM bridge_controls WHERE control_id=?", (control_id,))
                .fetchone()
            )
            if row is None:
                return None
            result = decode(TICKET, row[0])
            if result.format_version != 1:
                raise HubError(ErrorCode.STORAGE_CORRUPT)
            return result

        return await self.state._run(read)
