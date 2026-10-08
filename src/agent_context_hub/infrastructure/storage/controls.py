from agent_context_hub.domain.controls import ControlTicket

from .sqlite import SqliteState
from .ticket_codec import decode_ticket, minimized_payload


class SqliteControls:
    def __init__(self, state: SqliteState) -> None:
        self.state = state

    async def save(self, ticket: ControlTicket) -> None:
        def write() -> None:
            self.state._db().execute(
                "INSERT INTO bridge_controls VALUES(?,?)",
                (
                    ticket.control_id,
                    minimized_payload(ticket),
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
            return decode_ticket(row[0])

        return await self.state._run(read)
