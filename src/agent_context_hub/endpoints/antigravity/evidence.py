"""Correlate native sidecar messages, with no inference from search-index order.

Only the fields needed for the permitted delivery and its public final are decoded.
Unknown formats, rewrites and ambiguous rounds cannot manufacture a receipt.
"""

import hashlib
import sqlite3
import time
from dataclasses import dataclass, replace
from pathlib import Path

from agent_context_hub.adapters.message_rounds import peer_reference
from agent_context_hub.domain.message_routes import (
    CallerOrigin,
    ReplyGroup,
    RouteError,
    RouteObservation,
    RouteSession,
    RouteTask,
)

from .reader import AntigravityRecords, columns, read_stable, require, valid_id

MAX_BLOB = 2 << 20


def _integer(value: bytes, start: int) -> tuple[int, int]:
    result = 0
    for shift in range(0, 70, 7):
        if start >= len(value):
            break
        b = value[start]
        result |= (b & 127) << shift
        start += 1
        if b < 128 and result < 1 << 64:
            return result, start
    raise RouteError("antigravity_schema_changed")


class Fields:
    def __init__(self, raw: bytes) -> None:
        if type(raw) is not bytes or len(raw) > MAX_BLOB:
            raise RouteError("antigravity_record_limit")
        self.values: dict[int, list[tuple[int, int | bytes]]] = {}
        pos = count = 0
        while pos < len(raw):
            key, pos = _integer(raw, pos)
            number, wire = divmod(key, 8)
            count += 1
            if not number or wire not in {0, 1, 2, 5} or count > 8192:
                raise RouteError("antigravity_schema_changed")
            v: int | bytes
            if wire == 0:
                v, pos = _integer(raw, pos)
            else:
                size = 8 if wire == 1 else 4
                if wire == 2:
                    size, pos = _integer(raw, pos)
                if pos + size > len(raw):
                    raise RouteError("antigravity_schema_changed")
                v = raw[pos : pos + size]
                pos += size
            self.values.setdefault(number, []).append((wire, v))

    def _one(self, key: int, wire: int) -> int | bytes:
        entries = self.values.get(key, [])
        if not entries:
            return b"" if wire == 2 else 0
        if len(entries) != 1 or entries[0][0] != wire:
            raise RouteError("antigravity_schema_changed")
        return entries[0][1]

    def blob(self, key: int) -> bytes:
        b = self._one(key, 2)
        if not isinstance(b, bytes):
            raise RouteError("antigravity_schema_changed")
        return b

    def number(self, key: int) -> int:
        return int(self._one(key, 0))

    def text(self, key: int) -> str:
        try:
            return self.blob(key).decode("utf-8", errors="strict")
        except UnicodeError as exc:
            raise RouteError("antigravity_schema_changed") from exc

    def timestamp(self, key: int) -> float:
        value = Fields(self.blob(key))
        sec, ns = value.number(1), value.number(2)
        if ns >= 10**9 or sec > 253402300799:
            raise RouteError("antigravity_schema_changed")
        return sec + ns * 1e-9


def _identity(db: sqlite3.Connection, key: str) -> str:
    require(db.execute("PRAGMA user_version").fetchone()[0] == 1)
    columns(db, "trajectory_meta", {"trajectory_id": "TEXT", "cascade_id": "TEXT"})
    columns(
        db,
        "steps",
        {
            "idx": "INTEGER",
            "step_type": "INTEGER",
            "status": "INTEGER",
            "step_format": "INTEGER",
            "step_payload": "BLOB",
            "metadata": "BLOB",
        },
    )
    entries = db.execute("SELECT trajectory_id,cascade_id FROM trajectory_meta LIMIT 2").fetchall()
    require(len(entries) == 1 and entries[0][1] == key and valid_id(entries[0][0]))
    return str(entries[0][0])


def verify_identity(session: RouteSession) -> None:
    """A syntactically valid UUID is not evidence of a local chat."""
    key = session.actor_id
    read_stable(Path(session.source_path), lambda db: _identity(db, key), key=key)


def _last(db: sqlite3.Connection) -> int:
    return int(db.execute("SELECT coalesce(max(idx),-1) FROM steps").fetchone()[0])


def _blob(db: sqlite3.Connection, index: int) -> tuple[Fields, Fields]:
    row = db.execute(
        "SELECT step_type,status,step_format,metadata,step_payload FROM steps "
        "WHERE idx=? AND length(metadata)<=? AND length(step_payload)<=?",
        (index, MAX_BLOB, MAX_BLOB),
    ).fetchone()
    if not row:
        raise RouteError("antigravity_record_limit")
    kind, status, fmt, meta, raw = row
    data = Fields(raw)
    require(fmt == 0 and data.number(1) == kind and data.number(4) == status)
    require(bool(meta) and meta == data.blob(5))
    return data, Fields(meta)


def _boundary(db: sqlite3.Connection, index: int) -> str:
    if index < 0:
        return "start"
    row = db.execute(
        "SELECT step_type,status,step_format,metadata FROM steps "
        "WHERE idx=? AND length(metadata)<=?",
        (index, MAX_BLOB),
    ).fetchone()
    if not row:
        raise RouteError("source_generation_changed")
    # The status of a step may mature; the immutable creation identity may not change.
    info = Fields(row[3])
    return hashlib.sha256(
        f"{index}/{row[0]}/{row[2]}/".encode() + info.blob(1) + info.blob(12)
    ).hexdigest()


def capture(session: RouteSession) -> dict[str, object]:
    def read(db: sqlite3.Connection) -> dict[str, object]:
        end = _last(db)
        return {
            "trajectory": _identity(db, session.actor_id),
            "last": end,
            "boundary": _boundary(db, end),
            "generation": session.generation,
        }

    return read_stable(Path(session.source_path), read, key=session.actor_id)


@dataclass(frozen=True)
class Root:
    index: int
    item: str
    text: str
    execution: str
    created: float


def _root(
    db: sqlite3.Connection,
    index: int,
    key: str,
    expected: str | None = None,
) -> Root | None:
    data, meta = _blob(db, index)
    payload = Fields(data.blob(114)).blob(4)
    if not payload:
        return None
    msg = Fields(payload)
    if msg.number(11) or msg.text(2) != key:
        return None
    if expected is not None and msg.blob(4) != expected.encode("utf-8"):
        return None
    if not valid_id(msg.text(1)) or not meta.text(12):
        raise RouteError("antigravity_origin_unverified")
    return Root(index, msg.text(1), msg.text(4), meta.text(12), meta.timestamp(1))


def caller_origin(session: RouteSession) -> CallerOrigin:
    def read(db: sqlite3.Connection) -> CallerOrigin:
        trajectory = _identity(db, session.actor_id)
        msg = None
        roots = db.execute(
            "SELECT idx,step_type FROM steps WHERE step_type IN (14,101) ORDER BY idx DESC LIMIT 64"
        )
        for idx, kind in roots:
            native = f"{trajectory}/{idx}"
            if kind == 14:
                # A prompt alone never confers approval.
                return CallerOrigin(session, native, native, "automatic")
            data, _ = _blob(db, idx)
            packet = Fields(data.blob(114)).blob(4)
            if packet:
                note = Fields(packet)
                if note.number(11) == 1 and note.text(3) == "system":
                    continue
            msg = _root(db, idx, session.actor_id)
            break
        if not msg:
            raise RouteError("origin_chain_unverified")
        peer = peer_reference(msg.text)
        if not peer or peer[0] != "peer":
            raise RouteError("origin_chain_unverified")
        return CallerOrigin(
            session,
            msg.execution,
            msg.item,
            "peer",
            (peer[1],),
            (peer[2],),
            peer_item_ids=(msg.item,),
        )

    return read_stable(Path(session.source_path), read, key=session.actor_id)


def observe(records: AntigravityRecords, task: RouteTask) -> RouteObservation:
    rid = task.request_id
    dest = task.receiver
    floor = task.anchor.get("last")
    if not task.permit_id or not task.permit_at or type(floor) is not int:
        raise RouteError("antigravity_anchor_missing")
    sent_at = task.permit_at

    def read(db: sqlite3.Connection) -> RouteObservation:
        key = dest.actor_id
        if (
            _identity(db, key) != task.anchor.get("trajectory")
            or dest.generation != task.anchor.get("generation")
            or _last(db) < floor
            or _boundary(db, floor) != task.anchor.get("boundary")
        ):
            raise RouteError("source_generation_changed")
        rows = db.execute(
            "SELECT idx,step_type,status FROM steps WHERE idx>? ORDER BY idx LIMIT 2049", (floor,)
        ).fetchall()
        if len(rows) > 2048:
            raise RouteError("observation_limit")
        roots = []
        for idx, kind, status in rows:
            if kind != 101 or status != 3:
                continue
            root = _root(db, idx, key, task.envelope.body)
            if root and root.text == task.envelope.body and root.created >= sent_at - 2:
                roots.append(root)
        if not roots:
            return RouteObservation(rid, task.state, "native_input_pending")
        if len(roots) != 1:
            raise RouteError("native_input_ambiguous")
        root = roots[0]
        if (task.native_input and task.native_input != root.item) or (
            task.native_round and task.native_round != root.execution
        ):
            raise RouteError("native_input_conflict")
        evidence = {"message_id": root.item, "step": root.index, "execution": root.execution}
        pending = RouteObservation(
            rid,
            "awaiting_reply",
            "native_end_pending",
            root.execution,
            root.item,
            "queue",
            evidence=(evidence,) if not task.native_input else (),
        )
        final = ""
        end = -1
        for index, kind, status in rows:
            if index <= root.index:
                continue
            if kind == 101:
                data, _ = _blob(db, index)
                packet = Fields(data.blob(114)).blob(4)
                if not packet:
                    continue
                note = Fields(packet)
                if note.number(11) == 1 and note.text(3) == "system":
                    continue
            if kind in (14, 101):
                if not final:
                    raise RouteError("antigravity_reply_interleaved")
                break
            if kind != 15:
                # A completed checkpoint or tool log is not a new assistant answer.
                if status != 3:
                    return pending
                continue
            if status != 3:
                return pending
            data, meta = _blob(db, index)
            if meta.text(12) != root.execution:
                raise RouteError("antigravity_execution_changed")
            result = Fields(data.blob(20))
            if not pending.assistant_activity and not task.has_activity(root.execution, root.item):
                pending = replace(pending, assistant_activity=True)
            final = ""
            if (
                7 not in result.values
                and result.number(12) == 2
                and meta.timestamp(8) >= meta.timestamp(7) >= root.created > 0
            ):
                final = result.text(8) or result.text(1)
                end = index
        if not final:
            return pending
        raw = final.encode()
        if len(raw) > 1024 * 1024:
            raise RouteError("antigravity_record_limit")
        digest = hashlib.sha256(raw).hexdigest()
        group = ReplyGroup(
            hashlib.sha256(f"{key}/{root.item}/{end}/{digest}".encode()).hexdigest(),
            dest.session_id,
            dest.generation,
            root.execution,
            f"{root.execution}/{end}",
            final,
            digest,
            (rid,),
            ({**evidence, "final_step": end, "sha256": digest},),
            time.time(),
        )
        return RouteObservation(
            rid, "reply_received", None, root.execution, root.item, "queue", group, (evidence,)
        )

    return read_stable(records.path(dest.actor_id), read, key=dest.actor_id)
