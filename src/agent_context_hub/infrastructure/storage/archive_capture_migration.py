"""Conservative one-time classification of on-demand read sources; never deletes an archive."""

import json
import sqlite3
from dataclasses import asdict
from typing import Any

from pydantic import TypeAdapter

from agent_context_hub.domain.controls import ReadCopyEvidence
from agent_context_hub.domain.errors import HubError
from agent_context_hub.domain.native_hooks import HookAuthorization, HookObservation
from agent_context_hub.domain.recovery import NativeRecovery

from .archive_codec import source_session
from .sync_codec import PAIR, decode
from .ticket_codec import decode_ticket

ROW_TYPES: dict[str, tuple[TypeAdapter[Any], tuple[int, ...]]] = {
    "sync_pairs": (PAIR, (1, 2, 3, 4, 5, 6, 7, 8)),
    "read_copies": (TypeAdapter(ReadCopyEvidence), (1,)),
    "native_recoveries": (TypeAdapter(NativeRecovery), (1, 2, 3)),
    "hook_observations": (TypeAdapter(HookObservation), (1,)),
    "hook_authorizations": (TypeAdapter(HookAuthorization), (1,)),
}


def normalized(value: str) -> str:
    return value.replace("\\", "/").casefold()


def strings(value: object) -> set[str]:
    if isinstance(value, str):
        return {normalized(value)} if value else set()
    if isinstance(value, dict):
        return set().union(*(strings(item) for item in value.values()))
    if isinstance(value, (list, tuple)):
        return set().union(*(strings(item) for item in value))
    return set()


def a_references(db: sqlite3.Connection) -> tuple[dict[str, set[str]], tuple[str, ...]]:
    references: dict[str, set[str]] = {}
    unknown: set[str] = set()
    for table, (adapter, versions) in ROW_TYPES.items():
        found: set[str] = set()
        for (raw,) in db.execute(f"SELECT payload FROM {table}"):
            try:
                value = decode(adapter, raw)
                if value.format_version not in versions:
                    raise ValueError("unknown_version")
                found.update(strings(asdict(value)))
            except HubError, ValueError, TypeError, RecursionError:
                unknown.add(table)
        references[table] = found
    references["origin_aliases"] = {
        normalized(row[0]) for row in db.execute("SELECT source_key FROM origin_aliases")
    }
    controls: set[str] = set()
    for (raw,) in db.execute("SELECT payload FROM bridge_controls"):
        try:
            ticket = decode_ticket(raw)
            if ticket.operation in ("archive", "archive_source", "archive-source"):
                values = strings(ticket.arguments)
                if not values:
                    # Retention may have minimized the original selection arguments.
                    unknown.add("bridge_controls_archive_arguments")
                else:
                    controls.update(values)
        except HubError, ValueError, TypeError, RecursionError:
            unknown.add("bridge_controls")
    references["bridge_controls"] = controls
    return references, tuple(sorted(unknown))


def migrate_capture(db: sqlite3.Connection) -> None:
    """Runs inside the schema-014 transaction; unexpected A evidence preserves continuous."""
    references, unknown = a_references(db)
    for key, raw_source in list(db.execute("SELECT source_key,source_json FROM archive_sources")):
        earliest = db.execute(
            "SELECT snapshot_id FROM archive_snapshots WHERE source_key=? ORDER BY rowid LIMIT 1",
            (key,),
        ).fetchone()
        first = earliest[0] if earliest else None
        bound = bool(
            first
            and db.execute(
                "SELECT 1 FROM messaging_context_snapshots WHERE snapshot_id=?",
                (first,),
            ).fetchone()
        )
        evidence: dict[str, object] = {
            "first_snapshot": first,
            "first_snapshot_bound_by_b": bound,
            "unknown_a_evidence": list(unknown),
            "a_reference_tables": [],
            "manual_panel_selection_history": "not_recorded",
        }
        mode, reason = "continuous", "first_snapshot_not_bound_by_b"
        try:
            source = source_session(json.loads(raw_source))
            tokens = strings(
                (
                    key,
                    source.source_locator,
                    source.identity.session_id,
                    *source.session_ids,
                    *(
                        row[0]
                        for row in db.execute(
                            "SELECT snapshot_id FROM archive_snapshots WHERE source_key=?",
                            (key,),
                        )
                    ),
                )
            )
            used = sorted(table for table, values in references.items() if tokens & values)
            evidence["a_reference_tables"] = used
            if bound:
                if unknown:
                    reason = "unverified_a_evidence"
                elif used:
                    reason = "referenced_by_a"
                else:
                    mode, reason = "on_demand", "b_read_without_a_reference"
        except HubError, ValueError, TypeError, KeyError, RecursionError:
            reason = "source_identity_unverified"
        evidence["reason"] = reason
        db.execute("UPDATE archive_sources SET capture_mode=? WHERE source_key=?", (mode, key))
        db.execute(
            "INSERT INTO archive_capture_migration(source_key,capture_mode,evidence) VALUES(?,?,?)",
            (key, mode, json.dumps(evidence, ensure_ascii=False, allow_nan=False, sort_keys=True)),
        )
