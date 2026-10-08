import json
import time
from dataclasses import asdict

from pydantic import TypeAdapter

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.native_hooks import HookAuthorization, HookObservation
from agent_context_hub.infrastructure.runtime.drafts import validate_policy

from .retention import prune
from .sqlite import SqliteState
from .sync_codec import decode

OBSERVATION = TypeAdapter(HookObservation)
AUTHORIZATION = TypeAdapter(HookAuthorization)


class SqliteHooks:
    def __init__(self, state: SqliteState) -> None:
        self.state = state
        self._last_cleanup_attempt = -1000.0

    async def cleanup(self, now: float) -> dict[str, int]:
        if time.monotonic() - self._last_cleanup_attempt < 60:
            return {"observations": 0, "authorizations": 0}
        self._last_cleanup_attempt = time.monotonic()
        try:
            validate_policy(self.state.layout)
        except (OSError, ValueError, TypeError, HubError) as exc:
            raise HubError(ErrorCode.CONFIGURATION) from exc

        def clean() -> dict[str, int]:
            db = self.state._db()
            timeout = db.execute("PRAGMA busy_timeout").fetchone()[0]
            try:
                db.execute("PRAGMA busy_timeout=0")
                db.execute("BEGIN IMMEDIATE")
                deadline = time.monotonic() + 0.1
                db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
                result = prune(db, now)
                db.set_progress_handler(None, 0)
                db.execute("COMMIT")
                return result
            except BaseException:
                db.set_progress_handler(None, 0)
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
            finally:
                db.set_progress_handler(None, 0)
                db.execute(f"PRAGMA busy_timeout={int(timeout)}")

        return await self.state._run(clean)

    async def observe(self, value: HookObservation) -> None:
        def write() -> None:
            db = self.state._db()
            if db.execute(
                "SELECT 1 FROM hook_observation_tombstones WHERE observation_id=?",
                (value.observation_id,),
            ).fetchone():
                raise HubError(ErrorCode.RUNTIME_IDENTITY_REQUIRED)
            old = db.execute(
                "SELECT payload FROM hook_observations WHERE observation_id=?",
                (value.observation_id,),
            ).fetchone()
            payload = json.dumps(asdict(value), ensure_ascii=False, allow_nan=False)
            if old:
                if old[0] != payload:
                    raise HubError(ErrorCode.STALE_DECISION)
                return
            db.execute(
                "INSERT INTO hook_observations VALUES(?,?,?,?,?,?,?)",
                (
                    value.observation_id,
                    value.endpoint,
                    value.native_id,
                    value.desktop_id,
                    payload,
                    value.observed_at,
                    value.instance_id,
                ),
            )

        await self.state._run(lambda: self.state._transaction(self.state._view().generation, write))

    async def observation(self, identifier: str) -> HookObservation:
        def read() -> HookObservation:
            row = (
                self.state._db()
                .execute(
                    "SELECT payload FROM hook_observations WHERE observation_id=?", (identifier,)
                )
                .fetchone()
            )
            if row is None:
                if (
                    self.state._db()
                    .execute(
                        "SELECT 1 FROM hook_observation_tombstones WHERE observation_id=?",
                        (identifier,),
                    )
                    .fetchone()
                ):
                    raise HubError(ErrorCode.RUNTIME_IDENTITY_REQUIRED)
                raise HubError(ErrorCode.NOT_FOUND)
            value = decode(OBSERVATION, row[0])
            if value.format_version != 1:
                raise HubError(ErrorCode.STORAGE_CORRUPT)
            return value

        return await self.state._run(read)

    async def latest(self, endpoint: str, identity: str) -> HookObservation | None:
        def read() -> HookObservation | None:
            # Claude is addressed by the stable desktop identity, Codex by its native task ID.
            column = "desktop_id" if endpoint == "claude" else "native_id"
            row = (
                self.state._db()
                .execute(
                    f"SELECT payload FROM hook_observations WHERE endpoint=? AND {column}=? "
                    "ORDER BY rowid DESC LIMIT 1",
                    (endpoint, identity),
                )
                .fetchone()
            )
            if row is None:
                return None
            value = decode(OBSERVATION, row[0])
            if value.format_version != 1:
                raise HubError(ErrorCode.STORAGE_CORRUPT)
            return value

        return await self.state._run(read)

    async def authorize(self, proof: HookAuthorization) -> None:
        def write() -> None:
            self.state._db().execute(
                "INSERT INTO hook_authorizations VALUES(?,?,?,?,?)",
                (
                    proof.authorization_id,
                    proof.pair_id,
                    json.dumps(asdict(proof), ensure_ascii=False, allow_nan=False),
                    proof.expires_at,
                    proof.observation_id,
                ),
            )

        await self.state._run(lambda: self.state._transaction(self.state._view().generation, write))

    async def authorization(self, identifier: str) -> HookAuthorization:
        def read() -> HookAuthorization:
            row = (
                self.state._db()
                .execute(
                    "SELECT payload FROM hook_authorizations WHERE authorization_id=?",
                    (identifier,),
                )
                .fetchone()
            )
            if row is None:
                raise HubError(ErrorCode.RUNTIME_IDENTITY_REQUIRED)
            value = decode(AUTHORIZATION, row[0])
            if value.format_version != 1:
                raise HubError(ErrorCode.STORAGE_CORRUPT)
            return value

        return await self.state._run(read)
