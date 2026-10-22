"""Atomic reset periods and durable input cursors; never revisit an issued permit."""

import json
import sqlite3
import time
from collections.abc import Callable
from dataclasses import asdict, replace
from typing import cast

from pydantic import TypeAdapter

from agent_context_hub.domain.human_messages import HumanCursor, HumanEvent
from agent_context_hub.domain.message_routes import RouteError, RouteSession, RouteTask

SESSION = TypeAdapter(RouteSession)
CURSOR = TypeAdapter(HumanCursor)
Decode = Callable[[str], RouteTask]
Put = Callable[[sqlite3.Connection, RouteTask], RouteTask]


def budget_event(db: sqlite3.Connection, task: RouteTask, kind: str, amount: int) -> None:
    if task.chain_id is None:
        raise RouteError("origin_chain_unverified")
    db.execute(
        "INSERT INTO messaging_budget_events_v2 VALUES(?,?,?,?,?)",
        (task.chain_id, task.budget_epoch, task.request_id, kind, amount),
    )
    if task.budget_epoch == 0:
        db.execute(
            "INSERT INTO messaging_chain_events(chain_id,request_id,kind,amount) VALUES(?,?,?,?)",
            (task.chain_id, task.request_id, kind, amount),
        )
    delta = "reserved=reserved+?" if kind == "reserve" else "reserved=reserved-?"
    if kind == "consume":
        delta += ",used=used+1"
    db.execute(
        f"UPDATE messaging_chains SET {delta},revision=revision+1 WHERE chain_id=?",
        (amount, task.chain_id),
    )


def reset_budget(
    db: sqlite3.Connection, cid: str, event: dict[str, object], decode: Decode, put: Put
) -> None:
    key = str(event["event_key"])
    if db.execute(
        "SELECT 1 FROM messaging_budget_grants WHERE chain_id=? AND event_key=?", (cid, key)
    ).fetchone():
        return
    row = db.execute(
        "SELECT used,budget_epoch FROM messaging_chains WHERE chain_id=?", (cid,)
    ).fetchone()
    if row is None:
        raise RouteError("not_found")
    epoch = int(row[1]) + 1
    last = json.dumps({**event, "epoch": epoch}, ensure_ascii=False, separators=(",", ":"))
    db.execute(
        "UPDATE messaging_chains SET dispatch_limit=used+12,reserved=0,budget_epoch=?,"
        "epoch_used_base=used,last_reset=?,revision=revision+1 WHERE chain_id=?",
        (epoch, last, cid),
    )
    grant = json.dumps(
        {**event, "epoch": epoch, "used_floor": int(row[0]), "dispatch_limit": int(row[0]) + 12},
        ensure_ascii=False,
    )
    db.execute("INSERT INTO messaging_budget_grants VALUES(?,?,?,?)", (cid, epoch, key, grant))
    rows = db.execute(
        "SELECT payload FROM messaging_tasks_v2 WHERE chain_id=? AND permit_id IS NULL "
        "AND state IN ('queued','waking','blocked','budget_paused') ORDER BY sequence",
        (cid,),
    ).fetchall()
    for index, row in enumerate(rows):
        old = decode(row[0])
        reserve = index < 12
        value = replace(old, budget_epoch=epoch, budget_reserved=reserve)
        if reserve:
            if old.state == "budget_paused":
                value = replace(value, state="queued", reason=None)
            budget_event(db, value, "reserve", 1)
        else:
            value = replace(value, state="budget_paused", reason="chain_budget_exhausted")
        put(db, value)


def enroll(db: sqlite3.Connection, task: RouteTask) -> None:
    if task.chain_id is None:
        return
    sessions = {s.session_id: s for s in (task.sender, task.receiver)}
    for value in task.member_anchors:
        sid = str(value["session_id"])
        session = sessions[sid]
        cursor = CURSOR.validate_json(json.dumps(value["cursor"]), strict=True, extra="forbid")
        raw = json.dumps(asdict(session), ensure_ascii=False)
        db.execute(
            "INSERT OR IGNORE INTO messaging_chain_members VALUES(?,?,?,?,?)",
            (task.chain_id, sid, session.generation, cursor.offset, raw),
        )
        db.execute(
            "INSERT OR IGNORE INTO messaging_human_cursors VALUES(?,?,?,?,NULL)",
            (sid, session.generation, raw, json.dumps(asdict(cursor))),
        )


def commit_events(
    db: sqlite3.Connection,
    session: RouteSession,
    before: HumanCursor,
    after: HumanCursor,
    events: tuple[HumanEvent, ...],
    decode: Decode,
    put: Put,
) -> None:
    row = db.execute(
        "SELECT cursor_json FROM messaging_human_cursors WHERE session_id=? AND generation=?",
        (session.session_id, session.generation),
    ).fetchone()
    if row is None or CURSOR.validate_json(row[0], strict=True) != before:
        raise RouteError("revision_conflict")
    for event in events:
        existing = db.execute(
            "SELECT content_hash FROM messaging_human_events WHERE session_id=? "
            "AND generation=? AND message_id=?",
            (session.session_id, session.generation, event.message_id),
        ).fetchone()
        if existing is not None:
            if existing[0] != event.content_hash:
                raise RouteError("human_event_conflict")
            continue
        now = time.time()
        db.execute(
            "INSERT INTO messaging_human_events VALUES(?,?,?,?,?,?,?,?,?)",
            (
                session.session_id,
                session.generation,
                event.message_id,
                event.content_hash,
                event.start,
                event.end,
                event.record_hash,
                event.timestamp,
                now,
            ),
        )
        members = db.execute(
            "SELECT chain_id FROM messaging_chain_members WHERE session_id=? AND generation=? "
            "AND joined_offset>=0 AND joined_offset<=?",
            (session.session_id, session.generation, event.start),
        ).fetchall()
        key = json.dumps(
            [session.session_id, session.generation, event.message_id], separators=(",", ":")
        )
        for (cid,) in members:
            reset_budget(
                db,
                cid,
                {
                    "kind": "human",
                    "at": now,
                    "source_session_id": session.session_id,
                    "native_message_id": event.message_id if event.native_id else None,
                    "event_key": key,
                },
                decode,
                put,
            )
    db.execute(
        "UPDATE messaging_human_cursors SET cursor_json=?,error=? "
        "WHERE session_id=? AND generation=?",
        (
            json.dumps(asdict(after)),
            None if after.caught_up else "human_log_catching_up",
            session.session_id,
            session.generation,
        ),
    )


def cursor_rows(db: sqlite3.Connection) -> tuple[tuple[RouteSession, HumanCursor], ...]:
    return tuple(
        (SESSION.validate_json(row[0], strict=True), CURSOR.validate_json(row[1], strict=True))
        for row in db.execute("SELECT session_json,cursor_json FROM messaging_human_cursors")
    )


def blocked_chains(db: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in db.execute(
            "SELECT DISTINCT m.chain_id FROM messaging_chain_members m LEFT JOIN "
            "messaging_human_cursors c ON m.session_id=c.session_id AND m.generation=c.generation "
            "WHERE c.error IS NOT NULL OR c.session_id IS NULL OR m.joined_offset<0"
        )
    }


def scan_issues(db: sqlite3.Connection) -> list[dict[str, object]]:
    return [
        {"session_id": row[0], "code": row[1]}
        for row in db.execute(
            "SELECT session_id,error FROM messaging_human_cursors WHERE error IS NOT NULL"
        )
    ]


def reset_view(raw: object) -> dict[str, object] | None:
    return cast(dict[str, object], json.loads(str(raw))) if raw else None
