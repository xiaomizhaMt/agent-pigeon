"""Task usage accounting and diagnostic observation of human inputs."""

import json
import sqlite3
import time
from dataclasses import asdict, replace
from typing import Literal, cast

from pydantic import TypeAdapter

from agent_context_hub.domain.human_messages import HumanCursor, HumanEvent
from agent_context_hub.domain.message_routes import RouteError, RouteSession, RouteTask

SESSION = TypeAdapter(RouteSession)
CURSOR = TypeAdapter(HumanCursor)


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


def enroll(db: sqlite3.Connection, task: RouteTask) -> None:
    """Let the observer initialize new members at a verified native boundary in its own pass."""
    if task.chain_id is None:
        return
    for session in (task.sender, task.receiver):
        db.execute(
            "INSERT OR IGNORE INTO messaging_chain_members"
            "(chain_id,session_id,generation,joined_offset,session_json) VALUES(?,?,?,-1,?)",
            (task.chain_id, session.session_id, session.generation,
             json.dumps(asdict(session), ensure_ascii=False)),
        )


def commit_events(
    db: sqlite3.Connection,
    session: RouteSession,
    before: HumanCursor,
    after: HumanCursor,
    events: tuple[HumanEvent, ...],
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


def resume_source(
    db: sqlite3.Connection,
    previous: RouteSession,
    current: RouteSession,
    before: HumanCursor,
    after: HumanCursor,
) -> None:
    """Switch one verified native session atomically; task/permit records stay untouched."""
    row = db.execute(
        "SELECT session_json,cursor_json FROM messaging_human_cursors "
        "WHERE session_id=? AND generation=?",
        (previous.session_id, previous.generation),
    ).fetchone()
    if (
        row is None
        or SESSION.validate_json(row[0], strict=True) != previous
        or CURSOR.validate_json(row[1], strict=True) != before
        or not before.caught_up
        or current.session_id != previous.session_id
        or current.generation != previous.generation
        or after.not_before is None
    ):
        raise RouteError("revision_conflict")
    members = db.execute(
        "SELECT chain_id,joined_offset,session_json FROM messaging_chain_members "
        "WHERE session_id=? AND generation=?",
        (previous.session_id, previous.generation),
    ).fetchall()
    raw = json.dumps(asdict(current), ensure_ascii=False)
    for cid, offset, member_raw in members:
        member = SESSION.validate_json(member_raw, strict=True)
        if member.source_path not in (previous.source_path, current.source_path) or offset < 0:
            raise RouteError("human_source_changed")
        db.execute(
            "UPDATE messaging_chain_members SET joined_offset=?,session_json=? "
            "WHERE chain_id=? AND session_id=? AND generation=?",
            (
                offset if member.source_path == current.source_path else 0,
                raw,
                cid,
                previous.session_id,
                previous.generation,
            ),
        )
    db.execute(
        "UPDATE messaging_human_cursors SET session_json=?,cursor_json=?,error=? "
        "WHERE session_id=? AND generation=?",
        (
            raw,
            json.dumps(asdict(after)),
            "human_log_catching_up",
            previous.session_id,
            previous.generation,
        ),
    )


def repair_source(
    db: sqlite3.Connection,
    previous: RouteSession,
    current: RouteSession,
    before: HumanCursor,
    after: HumanCursor,
    members: tuple[tuple[str, int, str], ...],
    mode: Literal["metadata", "checkpoint"],
) -> None:
    """Operator-reviewed repair of derived source state; no task or budget changes.

    The runtime repair tool must verify the native directory, header and file proof.
    Keep the existing error until the ordinary observer successfully reads this source.
    """
    identity = ("session_id", "endpoint", "actor_id", "native_id", "generation", "source_path")
    if (
        previous.endpoint != "codex"
        or any(getattr(previous, key) != getattr(current, key) for key in identity)
        or previous.project_key == current.project_key
        or previous.project_kind != "project" or current.project_kind != "project"
        or mode not in ("metadata", "checkpoint")
        or mode == "metadata" and after != before
        or mode == "checkpoint" and (
            after.inode == before.inode or after.offset < before.offset
            or after.not_before is None or not after.caught_up
        )
    ):
        raise RouteError("human_repair_scope_changed")
    row = db.execute(
        "SELECT session_json,cursor_json FROM messaging_human_cursors "
        "WHERE session_id=? AND generation=?",
        (previous.session_id, previous.generation),
    ).fetchone()
    actual_members = tuple(db.execute(
        "SELECT chain_id,joined_offset,session_json FROM messaging_chain_members "
        "WHERE session_id=? AND generation=? ORDER BY chain_id",
        (previous.session_id, previous.generation),
    ).fetchall())
    if (
        row is None or SESSION.validate_json(row[0], strict=True, extra="forbid") != previous
        or CURSOR.validate_json(row[1], strict=True, extra="forbid") != before
        or actual_members != members
    ):
        raise RouteError("revision_conflict")
    updates = []
    for cid, offset, member_raw in members:
        member = SESSION.validate_json(member_raw, strict=True, extra="forbid")
        if (
            any(getattr(member, key) != getattr(previous, key) for key in identity)
            or member.project_key not in (previous.project_key, current.project_key)
            or offset < 0 or mode == "checkpoint" and offset > after.offset
        ):
            raise RouteError("human_repair_member_conflict")
        updated = replace(
            member, project_key=current.project_key,
            project_directory=current.project_directory, project_kind=current.project_kind,
        )
        updates.append((
            after.offset if mode == "checkpoint" else offset,
            json.dumps(asdict(updated), ensure_ascii=False), cid,
            previous.session_id, previous.generation,
        ))
    db.executemany(
        "UPDATE messaging_chain_members SET joined_offset=?,session_json=? "
        "WHERE chain_id=? AND session_id=? AND generation=?", updates,
    )
    db.execute(
        "UPDATE messaging_human_cursors SET session_json=?,cursor_json=? "
        "WHERE session_id=? AND generation=?",
        (json.dumps(asdict(current), ensure_ascii=False), json.dumps(asdict(after)),
         previous.session_id, previous.generation),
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
