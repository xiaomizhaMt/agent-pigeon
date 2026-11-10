"""Explicit, reviewed Codex source repair. Planning is read-only; apply requires a stopped Hub.

No receipt, permit, quota, human event, native log or client configuration is rewritten.
An inode replacement uses a new EOF checkpoint and cannot replay old human input.
"""

import argparse
import asyncio
import hashlib
import json
import os
import sqlite3
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import TypeAdapter, ValidationError

from agent_context_hub.domain.errors import HubError
from agent_context_hub.domain.human_messages import HumanCursor
from agent_context_hub.domain.message_routes import RouteError, RouteSession, split_session
from agent_context_hub.infrastructure.client_projects import LocalClientProjects
from agent_context_hub.infrastructure.native_clients import LocalCurrentClients
from agent_context_hub.infrastructure.sources import LocalSources
from agent_context_hub.infrastructure.storage.human_budget import CURSOR, SESSION
from agent_context_hub.infrastructure.storage.message_routes import SqliteMessageRoutes
from agent_context_hub.infrastructure.storage.sqlite import SqliteState

from .b_state import layout_for
from .files import atomic_write
from .generation_integrity import verify_code, verify_config
from .human_observer import initial_cursor
from .human_source import source_time
from .install_lock import InstallationLock
from .instance import StoreInstance
from .lifecycle_files import json_doc, plain, raw_file
from .paths import StoreLayout
from .qualification_generations import GenerationStore
from .route_directory import InstalledRouteDirectory
from .route_sources import source_path

Mode = Literal["metadata", "checkpoint"]
FORMAT: Literal["ach.human-source-repair/1"] = "ach.human-source-repair/1"


def canonical(value: object) -> bytes:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return (text + "\n").encode()


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class RepairPlan:
    format: Literal["ach.human-source-repair/1"]
    store_id: str
    mode: Mode
    from_project: str
    to_project: str
    previous: RouteSession
    current: RouteSession
    before: HumanCursor
    members: tuple[tuple[str, int, str], ...]
    source_inode: int
    header_sha256: str
    floor: HumanCursor
    planned_at: str


PLAN = TypeAdapter(RepairPlan)


def project_path(value: str) -> str:
    path = Path(value)
    if not path.is_absolute() or path.drive.startswith("\\\\"):
        raise RouteError("human_repair_scope_changed")
    plain(path)
    return os.path.normcase(str(path))


def scope(
    previous: RouteSession, observed: RouteSession, old_project: str, new_project: str,
) -> RouteSession:
    keys = ("session_id", "endpoint", "actor_id", "native_id", "generation", "source_path")
    if (
        previous.endpoint != "codex"
        or any(getattr(previous, key) != getattr(observed, key) for key in keys)
        or previous.project_kind != "project" or observed.project_kind != "project"
        or project_path(previous.project_directory) != project_path(old_project)
        or project_path(observed.project_directory) != project_path(new_project)
        or project_path(old_project) == project_path(new_project)
        or previous.project_key == observed.project_key
        or not Path(new_project).is_dir()
    ):
        raise RouteError("human_repair_scope_changed")
    # Volatile titles/activity/permission observations are not relocation authority.
    return replace(
        previous, project_key=observed.project_key,
        project_directory=observed.project_directory, project_kind=observed.project_kind,
    )


def proof(session: RouteSession, cursor: HumanCursor) -> tuple[int, str]:
    """One bounded header plus one bounded cursor tail; append-only growth is allowed."""
    path = source_path(session)
    with path.open("rb") as stream:
        stat = os.fstat(stream.fileno())
        header = stream.readline(65537)
        try:
            record = json.loads(header)
            payload = record["payload"]
            if (
                len(header) > 65536 or not header.endswith(b"\n")
                or record["type"] != "session_meta" or payload["id"] != session.actor_id
                or session.native_id != session.actor_id or session.endpoint != "codex"
            ):
                raise ValueError("identity")
            source_time(payload["timestamp"])
        except (ValueError, TypeError, KeyError, RecursionError):
            raise RouteError("human_source_unverified") from None
        if cursor.offset < len(header) or stat.st_size < cursor.offset:
            raise RouteError("human_source_changed")
        stream.seek(max(0, cursor.offset - 2048))
        if digest(stream.read(min(cursor.offset, 2048))) != cursor.tail_hash:
            raise RouteError("human_source_changed")
        if path.stat().st_ino != stat.st_ino or os.fstat(stream.fileno()).st_size < stat.st_size:
            raise RouteError("human_source_changed")
    return stat.st_ino, digest(header)


def prepare(
    store_id: str, previous: RouteSession, observed: RouteSession, before: HumanCursor,
    members: tuple[tuple[str, int, str], ...], mode: Mode, old_project: str, new_project: str,
) -> RepairPlan:
    current = scope(previous, observed, old_project, new_project)
    inode, signature = proof(current, before)
    if mode == "metadata":
        if inode != before.inode:
            raise RouteError("human_repair_checkpoint_required")
        floor = before
    elif mode == "checkpoint":
        if inode == before.inode:
            raise RouteError("human_repair_metadata_only")
        floor = initial_cursor(current)
        if floor.inode != inode or floor.offset < before.offset:
            raise RouteError("human_source_changed")
    else:
        raise RouteError("human_repair_scope_changed")
    if proof(current, floor) != (inode, signature):
        raise RouteError("human_source_changed")
    return RepairPlan(
        FORMAT, store_id, mode, old_project, new_project, previous, current, before,
        members, inode, signature, floor, datetime.now(UTC).isoformat(),
    )


def recheck(plan: RepairPlan, observed: RouteSession) -> HumanCursor:
    if scope(plan.previous, observed, plan.from_project, plan.to_project) != plan.current:
        raise RouteError("human_repair_scope_changed")
    expected = (plan.source_inode, plan.header_sha256)
    if proof(plan.current, plan.before) != expected or proof(plan.current, plan.floor) != expected:
        raise RouteError("human_source_changed")
    if plan.mode == "metadata":
        if plan.before.inode != plan.source_inode or plan.floor != plan.before:
            raise RouteError("human_repair_scope_changed")
        return plan.before
    if plan.source_inode == plan.before.inode:
        raise RouteError("human_repair_scope_changed")
    after = initial_cursor(plan.current)
    cutoff = datetime.now(UTC).isoformat()
    if (
        after.inode != plan.source_inode or after.offset < plan.floor.offset
        or source_time(cutoff) < source_time(plan.planned_at)
        or proof(plan.current, after) != expected
    ):
        raise RouteError("human_source_changed")
    return replace(after, not_before=cutoff)


def directory(layout: StoreLayout) -> InstalledRouteDirectory:
    config = json_doc(raw_file(layout.child("config.json")))
    meta = config["client_metadata"]
    projects = LocalClientProjects(
        codex_state=Path(meta["codex_state"]),
        claude_roots=tuple(Path(p) for p in meta["claude_roots"]),
    )
    return InstalledRouteDirectory(
        LocalCurrentClients(projects, LocalSources()), tuple(config["messaging_projects"]),
    )


def read_state(
    layout: StoreLayout, session_id: str, generation: str,
) -> tuple[str, RouteSession, HumanCursor, tuple[tuple[str, int, str], ...]]:
    identity = json_doc(raw_file(layout.child("identity.json")))
    with sqlite3.connect(layout.child("state.sqlite").as_uri() + "?mode=ro", uri=True) as db:
        if db.execute("PRAGMA user_version").fetchone()[0] != 15:
            raise RouteError("human_repair_schema_changed")
        store_id = str(db.execute("SELECT store_id FROM hub_meta WHERE id=1").fetchone()[0])
        if identity.get("store_id") != store_id:
            raise RouteError("human_repair_store_changed")
        row = db.execute(
            "SELECT session_json,cursor_json,error FROM messaging_human_cursors "
            "WHERE session_id=? AND generation=?", (session_id, generation),
        ).fetchone()
        if row is None or row[2] not in (None, "human_source_changed", "human_log_catching_up"):
            raise RouteError("human_repair_cursor_unavailable")
        members = tuple(
            (str(r[0]), int(r[1]), str(r[2])) for r in db.execute(
                "SELECT chain_id,joined_offset,session_json FROM messaging_chain_members "
                "WHERE session_id=? AND generation=? ORDER BY chain_id", (session_id, generation),
            )
        )
        return (
            store_id, SESSION.validate_json(row[0], strict=True, extra="forbid"),
            CURSOR.validate_json(row[1], strict=True, extra="forbid"), members,
        )


async def make_plan(
    layout: StoreLayout, session_id: str, mode: Mode, old_project: str, new_project: str,
) -> RepairPlan:
    if split_session(session_id)[0] != "codex":
        raise RouteError("human_repair_codex_only")
    current = await directory(layout).identify(session_id, _include_permission=False)
    store_id, previous, before, members = read_state(layout, session_id, current.generation)
    return prepare(store_id, previous, current, before, members, mode, old_project, new_project)


def require_qualified_tool(layout: StoreLayout) -> None:
    generation = GenerationStore(layout).current()
    if generation is None:
        raise RouteError("human_repair_code_unqualified")
    value = generation.value()
    this_file = Path(__file__).resolve()
    if (
        value.get("enabled") is not True
        or value["code_files"].get(str(this_file)) != digest(this_file.read_bytes())
    ):
        raise RouteError("human_repair_code_unqualified")
    verify_code(value, full=True)
    verify_config(value, layout.child("config.json"))


async def apply_plan(layout: StoreLayout, raw: bytes, expected: str) -> dict[str, object]:
    if len(raw) > 2 * 1024 * 1024 or digest(raw) != expected:
        raise RouteError("human_repair_plan_changed")
    plan = PLAN.validate_json(raw, strict=True, extra="forbid")
    # There is no shutdown or automatic enable in this command. The operator stops
    # the owned service first; the OS-held store lock independently proves exclusivity.
    with InstallationLock(layout), StoreInstance(layout):
        require_qualified_tool(layout)
        current = await directory(layout).identify(
            plan.previous.session_id, _include_permission=False,
        )
        store_id, previous, before, members = read_state(
            layout, plan.previous.session_id, plan.previous.generation,
        )
        if store_id != plan.store_id:
            raise RouteError("human_repair_store_changed")
        manifest = layout.child("manifests", "human-source-repair-" + expected + ".json")
        journal = layout.child("logs", "human-source-repair-" + expected + ".json")
        if journal.exists():
            saved = json_doc(raw_file(journal))
            if (
                saved.get("plan_sha256") != expected
                or saved.get("format") != "ach.human-source-repair-result/1"
                or saved.get("session_id") != plan.previous.session_id
                or saved.get("mode") != plan.mode
                or not manifest.exists() or manifest.read_bytes() != raw
            ):
                raise RouteError("human_repair_audit_conflict")
            if saved.get("state") == "applied":
                return {
                    "state": "already_applied", "plan_sha256": expected,
                    "current_health_not_asserted": True,
                }
            if (
                saved.get("state") == "prepared"
                and previous == plan.current
                and asdict(before) == saved.get("after_cursor")
            ):
                saved["state"] = "applied"
                atomic_write(layout, journal, canonical(saved))
                return {"state": "audit_recovered", "plan_sha256": expected}
        if (previous, before, members) != (plan.previous, plan.before, plan.members):
            raise RouteError("revision_conflict")
        after = recheck(plan, current)
        if manifest.exists() and manifest.read_bytes() != raw:
            raise RouteError("human_repair_audit_conflict")
        if not manifest.exists():
            atomic_write(layout, manifest, raw)
        receipt: dict[str, object] = {
            "format": "ach.human-source-repair-result/1", "plan_sha256": expected,
            "state": "prepared", "session_id": previous.session_id, "mode": plan.mode,
            "after_cursor": asdict(after), "at": datetime.now(UTC).isoformat(),
            "task_or_budget_changes": False,
        }
        atomic_write(layout, journal, canonical(receipt))
        state = SqliteState(layout, store_id)
        await state.open()
        try:
            # Recheck after opening the database and before the short CAS transaction.
            current = await directory(layout).identify(
                previous.session_id, _include_permission=False,
            )
            if scope(previous, current, plan.from_project, plan.to_project) != plan.current:
                raise RouteError("human_repair_scope_changed")
            if proof(plan.current, after) != (plan.source_inode, plan.header_sha256):
                raise RouteError("human_source_changed")
            await SqliteMessageRoutes(state).repair_human_source(
                previous, plan.current, before, after, members, plan.mode,
            )
        finally:
            await state.close()
        receipt["state"] = "applied"
        try:
            atomic_write(layout, journal, canonical(receipt))
        except OSError:
            return {"state": "applied_audit_pending", "plan_sha256": expected}
        return {
            "state": "applied", "plan_sha256": expected, "mode": plan.mode,
            "error_clearance": "ordinary_observer_after_successful_read",
            "history_replayed": False, "task_or_budget_changes": False,
        }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", type=Path)
    sub = parser.add_subparsers(dest="action", required=True)
    plan = sub.add_parser("plan")
    plan.add_argument("--session", required=True)
    plan.add_argument("--mode", choices=("metadata", "checkpoint"), required=True)
    plan.add_argument("--from-project", required=True)
    plan.add_argument("--to-project", required=True)
    plan.add_argument("--out", type=Path, required=True)
    apply = sub.add_parser("apply")
    apply.add_argument("--plan", type=Path, required=True)
    apply.add_argument("--expect-plan", required=True)
    apply.add_argument("--apply", action="store_true", required=True)
    args = parser.parse_args()
    try:
        layout = layout_for(args.store)
        if args.action == "plan":
            value = asyncio.run(make_plan(
                layout, args.session, args.mode, args.from_project, args.to_project,
            ))
            raw = canonical(asdict(value))
            with args.out.open("xb") as stream:
                stream.write(raw)
            result: dict[str, object] = {
                "state": "preview", "plan_sha256": digest(raw), "mode": args.mode,
            }
        else:
            result = asyncio.run(apply_plan(layout, args.plan.read_bytes(), args.expect_plan))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (RouteError, HubError, ValidationError, OSError) as error:
        result = {"state": "stopped", "code": getattr(error, "code", type(error).__name__)}
        print(json.dumps(result))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
