import json
from dataclasses import asdict, replace

from pydantic import TypeAdapter

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.runtime_identity import RuntimeProbe

from .sqlite import SqliteState
from .sync_codec import decode

PROBE = TypeAdapter(RuntimeProbe)


def read(raw: str) -> RuntimeProbe:
    value = decode(PROBE, raw)
    if value.format_version != 1:
        raise HubError(ErrorCode.STORAGE_CORRUPT)
    return value


class SqliteProbes:
    def __init__(self, state: SqliteState) -> None:
        self.state = state

    async def get(self, probe_id: str) -> RuntimeProbe:
        def lookup() -> RuntimeProbe:
            row = (
                self.state._db()
                .execute("SELECT payload FROM runtime_probes WHERE probe_id=?", (probe_id,))
                .fetchone()
            )
            if row is None:
                raise HubError(ErrorCode.NOT_FOUND)
            return read(row[0])

        return await self.state._run(lookup)

    async def latest(self, pair_id: str, purpose: str) -> RuntimeProbe | None:
        def lookup() -> RuntimeProbe | None:
            row = (
                self.state._db()
                .execute(
                    "SELECT payload FROM runtime_probes WHERE pair_id=? AND purpose=? "
                    "ORDER BY rowid DESC LIMIT 1",
                    (pair_id, purpose),
                )
                .fetchone()
            )
            return None if row is None else read(row[0])

        return await self.state._run(lookup)

    async def for_source(self, source_key: str) -> tuple[RuntimeProbe, ...]:
        return await self.state._run(
            lambda: tuple(
                read(row[0])
                for row in self.state._db().execute(
                    "SELECT payload FROM runtime_probes WHERE source_key=? ORDER BY rowid",
                    (source_key,),
                )
            )
        )

    async def save(self, probe: RuntimeProbe, expected: int | None) -> None:
        def write() -> None:
            db = self.state._db()
            row = db.execute(
                "SELECT revision,payload FROM runtime_probes WHERE probe_id=?", (probe.probe_id,)
            ).fetchone()
            if (None if row is None else row[0]) != expected:
                raise HubError(ErrorCode.STALE_DECISION)
            if row is None:
                if (
                    probe.state != "issued"
                    or probe.revision != 1
                    or probe.desktop_id is not None
                    or probe.log_id is not None
                ):
                    raise HubError(ErrorCode.INVALID_INPUT)
            else:
                previous = read(row[1])
                if (
                    (previous.state, probe.state)
                    not in (("issued", "reported"), ("reported", "used"))
                    or probe.revision != previous.revision + 1
                    or replace(
                        previous,
                        revision=probe.revision,
                        state=probe.state,
                        desktop_id=probe.desktop_id,
                        log_id=probe.log_id,
                    )
                    != probe
                    or previous.state == "reported"
                    and (previous.desktop_id, previous.log_id) != (probe.desktop_id, probe.log_id)
                ):
                    raise HubError(ErrorCode.STORAGE_CORRUPT)
            db.execute(
                "INSERT INTO runtime_probes VALUES(?,?,?,?,?,?) ON CONFLICT(probe_id) "
                "DO UPDATE SET revision=excluded.revision,payload=excluded.payload",
                (
                    probe.probe_id,
                    probe.pair_id,
                    probe.purpose,
                    probe.source_key,
                    probe.revision,
                    json.dumps(
                        asdict(probe), ensure_ascii=False, allow_nan=False, separators=(",", ":")
                    ),
                ),
            )

        await self.state._run(lambda: self.state._transaction(self.state._view().generation, write))
