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

DAYS = 7 * 86400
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


def prune(db: sqlite3.Connection, now: float, *, limit: int = 64) -> dict[str, int]:
    if not math.isfinite(now) or now < 0:
        return {"observations": 0, "authorizations": 0}
    previous = db.execute(
        "SELECT last_seen,last_cleaned FROM retention_runs WHERE kind='identity'"
    ).fetchone()
    if previous and (now < previous[0] or now - previous[1] < 3600):
        if now >= previous[0]:
            db.execute("UPDATE retention_runs SET last_seen=? WHERE kind='identity'", (now,))
        return {"observations": 0, "authorizations": 0}
    db.execute("PRAGMA secure_delete=ON")
    expired = db.execute(
        "SELECT authorization_id FROM hook_authorizations WHERE expires_at>=0 AND expires_at<=? "
        "ORDER BY expires_at, rowid LIMIT ?",
        (now - DAYS, limit),
    ).fetchall()
    for (identifier,) in expired:
        db.execute(
            "DELETE FROM hook_authorizations WHERE authorization_id=? AND expires_at<=?",
            (identifier, now - DAYS),
        )
    observations = db.execute(
        "SELECT o.observation_id,o.observed_at,o.instance_id FROM hook_observations o "
        "WHERE o.observed_at>=0 AND o.observed_at<=? AND o.instance_id IS NOT NULL "
        "AND EXISTS (SELECT 1 FROM hook_observations newer WHERE newer.endpoint=o.endpoint "
        "AND ((o.endpoint='claude' AND newer.desktop_id IS o.desktop_id) "
        "OR (o.endpoint='codex' AND newer.native_id=o.native_id)) AND newer.rowid>o.rowid) "
        "AND NOT EXISTS (SELECT 1 FROM hook_authorizations a "
        "WHERE a.observation_id=o.observation_id "
        "AND a.expires_at>?) AND NOT EXISTS (SELECT 1 FROM native_recoveries r "
        "WHERE r.observation_id=o.observation_id AND r.state='proposed' AND r.expires_at>?) "
        "ORDER BY o.observed_at,o.rowid LIMIT ?",
        (now - DAYS, now, now, limit),
    ).fetchall()
    for identifier, at, instance in observations:
        db.execute(
            "INSERT INTO hook_observation_tombstones VALUES(?,?,?)", (identifier, at, instance)
        )
        db.execute("DELETE FROM hook_observations WHERE observation_id=?", (identifier,))
    db.execute(
        "INSERT INTO retention_runs VALUES('identity',?,?) ON CONFLICT(kind) DO UPDATE "
        "SET last_seen=excluded.last_seen,last_cleaned=excluded.last_cleaned",
        (now, now),
    )
    return {"observations": len(observations), "authorizations": len(expired)}
