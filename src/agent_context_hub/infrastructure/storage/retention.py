"""Small transactional cleanup batches; event IDs never regain their freshness."""

import math
import sqlite3
from collections.abc import Iterator

from pydantic import TypeAdapter

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.native_hooks import HookAuthorization, HookObservation
from agent_context_hub.domain.recovery import NativeRecovery

from .sync_codec import decode
from .ticket_codec import decode_ticket, minimized_payload

OBSERVATION = TypeAdapter(HookObservation)
AUTHORIZATION = TypeAdapter(HookAuthorization)
RECOVERY = TypeAdapter(NativeRecovery)


def _rows(db: sqlite3.Connection, table: str, identifier: str) -> Iterator[tuple[str, str]]:
    # Only these owned schemas may be interpolated; identifiers never come from records.
    if (table, identifier) not in (
        ("bridge_controls", "control_id"),
        ("hook_observations", "observation_id"),
        ("hook_authorizations", "authorization_id"),
        ("native_recoveries", "recovery_id"),
    ):
        raise HubError(ErrorCode.STORAGE_CORRUPT)
    last: int | None = None
    while True:
        row = db.execute(
            f"SELECT rowid,{identifier},payload FROM {table} "
            + ("WHERE rowid>? " if last is not None else "")
            + "ORDER BY rowid LIMIT 1",
            (last,) if last is not None else (),
        ).fetchone()
        if row is None:
            return
        last = row[0]
        yield row[1], row[2]


def migrate(db: sqlite3.Connection) -> None:
    # The calling schema migration owns a backup and one all-or-nothing transaction.
    for identifier, raw in _rows(db, "bridge_controls", "control_id"):
        value = decode_ticket(raw)
        if value.control_id != identifier:
            raise HubError(ErrorCode.STORAGE_CORRUPT)
        db.execute(
            "UPDATE bridge_controls SET payload=? WHERE control_id=?",
            (minimized_payload(value), identifier),
        )
    for identifier, raw in _rows(db, "hook_observations", "observation_id"):
        observed = decode(OBSERVATION, raw)
        if (
            observed.observation_id != identifier
            or observed.format_version != 1
            or not math.isfinite(observed.observed_at)
            or observed.observed_at < 0
        ):
            raise HubError(ErrorCode.STORAGE_CORRUPT)
        db.execute(
            "UPDATE hook_observations SET observed_at=?,instance_id=? WHERE observation_id=?",
            (observed.observed_at, observed.instance_id, identifier),
        )
    for identifier, raw in _rows(db, "hook_authorizations", "authorization_id"):
        proof = decode(AUTHORIZATION, raw)
        if (
            proof.authorization_id != identifier
            or proof.format_version != 1
            or not math.isfinite(proof.expires_at)
            or not math.isfinite(proof.issued_at)
            or not 0 <= proof.issued_at <= proof.expires_at
        ):
            raise HubError(ErrorCode.STORAGE_CORRUPT)
        db.execute(
            "UPDATE hook_authorizations SET expires_at=?,observation_id=? WHERE authorization_id=?",
            (proof.expires_at, proof.observation_id, identifier),
        )
    for identifier, raw in _rows(db, "native_recoveries", "recovery_id"):
        plan = decode(RECOVERY, raw)
        if plan.recovery_id != identifier or plan.format_version not in (1, 2, 3):
            raise HubError(ErrorCode.STORAGE_CORRUPT)
        db.execute(
            "UPDATE native_recoveries SET observation_id=?,expires_at=?,state=? "
            "WHERE recovery_id=?",
            (plan.observation_id, plan.expires_at, plan.state, identifier),
        )


