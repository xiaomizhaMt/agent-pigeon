import json
from dataclasses import asdict, replace

from pydantic import TypeAdapter

from agent_context_hub.domain.controls import ReadCopyEvidence
from agent_context_hub.domain.errors import ErrorCode, HubError

from .sqlite import SqliteState
from .sync_codec import decode

COPY = TypeAdapter(ReadCopyEvidence)


class SqliteReadCopies:
    def __init__(self, state: SqliteState) -> None:
        self.state = state

    async def origins(self, pair_id: str) -> frozenset[str]:
        return await self.state._run(
            lambda: frozenset(
                row[0]
                for row in self.state._db().execute(
                    "SELECT result_origin FROM read_copies WHERE pair_id=?", (pair_id,)
                )
            )
        )

    async def save(self, value: ReadCopyEvidence) -> None:
        def write() -> None:
            db = self.state._db()
            row = db.execute(
                "SELECT payload FROM read_copies WHERE pair_id=? AND result_origin=?",
                (value.pair_id, value.result_origin),
            ).fetchone()
            if row is not None:
                old = decode(COPY, row[0])
                # A later immutable snapshot can contain the exact same source record.
                if (
                    old.format_version != 1
                    or replace(old, source_snapshot=value.source_snapshot) != value
                ):
                    raise HubError(ErrorCode.STORAGE_CORRUPT)
                return
            db.execute(
                "INSERT INTO read_copies VALUES(?,?,?,?)",
                (
                    value.pair_id,
                    value.result_origin,
                    value.control_id,
                    json.dumps(asdict(value), ensure_ascii=False, allow_nan=False),
                ),
            )

        await self.state._run(lambda: self.state._transaction(self.state._view().generation, write))
