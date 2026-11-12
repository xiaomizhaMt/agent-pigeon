"""Bounded offline reads of historical tables; never opens the migration writer."""

import base64
import hashlib
import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from agent_context_hub.domain.message_routes import RouteError

TABLES = frozenset(
    (
        "hub_meta",
        "review_requests",
        "user_decisions",
        "archive_sources",
        "archive_snapshots",
        "archive_index",
        "sync_pairs",
        "sync_deliveries",
        "sync_decisions",
        "sync_receipts",
        "runtime_probes",
        "hook_observations",
        "hook_authorizations",
        "bridge_controls",
        "native_recoveries",
        "origin_aliases",
        "read_copies",
        "legacy_guard_associations",
        "hook_observation_tombstones",
        "retention_runs",
        "messaging_members",
        "messaging_bindings",
        "messaging_tasks",
        "messaging_rounds",
    )
)
CREDENTIALS = frozenset(
    (
        "token",
        "hooktoken",
        "receivertoken",
        "leasetoken",
        "password",
        "secret",
        "privatekey",
        "apikey",
        "authorization",
        "bearer",
        "credential",
        "credentials",
        "authtoken",
        "nativetoken",
        "claudecodemessagingtoken",
        "claudecodemessagingsocket",
    )
)


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def normalized(value: str) -> str:
    return value.casefold().replace("_", "").replace("-", "")


def redact(value: object, path: str, omitted: list[str]) -> object:
    if isinstance(value, dict):
        result: dict[str, object] = {}
        for key, item in value.items():
            child = path + "/" + str(key)
            if normalized(str(key)) in CREDENTIALS:
                omitted.append(child)
                result[key] = {"omitted": "credential"}
            else:
                result[key] = redact(item, child, omitted)
        return result
    if isinstance(value, list):
        return [redact(item, path + "/" + str(i), omitted) for i, item in enumerate(value)]
    return value


def validate_payload(table: str, raw: str, *, column: str = "payload") -> str:
    """Validate recognized legacy payloads without changing the exported original string."""
    try:
        if column not in ("payload", "source_json"):
            json.loads(raw)
            return "json_only"
        if table in ("sync_pairs", "sync_deliveries", "sync_receipts"):
            from .sync_codec import DELIVERY, PAIR, RECEIPT, decode

            if table == "sync_pairs":
                decode(PAIR, raw)
            elif table == "sync_deliveries":
                decode(DELIVERY, raw)
            else:
                decode(RECEIPT, raw)
        elif table == "bridge_controls":
            from .ticket_codec import decode_ticket

            decode_ticket(raw)
        elif table == "archive_sources":
            from .archive_codec import source_session

            source_session(json.loads(raw))
        elif table == "messaging_tasks":
            from pydantic import TypeAdapter

            from agent_context_hub.domain.message_tasks import MessageTask

            TypeAdapter(MessageTask).validate_json(raw)
        elif table == "review_requests":
            from agent_context_hub.infrastructure.runtime.codec import review_request

            review_request(json.loads(raw))
        elif table == "legacy_guard_associations":
            from .legacy_codec import association

            association(raw)
        elif table in (
            "messaging_members",
            "messaging_bindings",
            "hook_observations",
            "hook_authorizations",
            "native_recoveries",
            "read_copies",
            "runtime_probes",
            "sync_decisions",
        ):
            from pydantic import TypeAdapter

            from agent_context_hub.domain.controls import ReadCopyEvidence
            from agent_context_hub.domain.messaging import MessageBinding
            from agent_context_hub.domain.messaging_peers import MemberApproval
            from agent_context_hub.domain.native_hooks import HookAuthorization, HookObservation
            from agent_context_hub.domain.recovery import NativeRecovery
            from agent_context_hub.domain.runtime_identity import RuntimeProbe
            from agent_context_hub.domain.sync import SyncDecision

            from .sync_codec import decode

            models = {
                "messaging_members": MemberApproval,
                "messaging_bindings": MessageBinding,
                "hook_observations": HookObservation,
                "hook_authorizations": HookAuthorization,
                "native_recoveries": NativeRecovery,
                "read_copies": ReadCopyEvidence,
                "runtime_probes": RuntimeProbe,
                "sync_decisions": SyncDecision,
            }
            decode(TypeAdapter(models[table]), raw)
        else:
            json.loads(raw)
            return "json_only"
        return "validated"
    except Exception:
        return "unrecognized_payload"


def row_document(table: str, row: sqlite3.Row) -> bytes:
    columns: dict[str, object] = {}
    omitted: list[str] = []
    formats: dict[str, str] = {}
    for name in row.keys():
        if name == "_history_rowid":
            continue
        value = row[name]
        if normalized(name) in CREDENTIALS:
            omitted.append(name)
            columns[name] = {"omitted": "credential"}
            continue
        if isinstance(value, str) and (
            name in ("payload", "source_json", "evidence") or name.endswith("_json")
        ):
            formats[name] = validate_payload(table, value, column=name)
            try:
                parsed = json.loads(value)
                count = len(omitted)
                safe = redact(parsed, name, omitted)
                columns[name] = (
                    value if len(omitted) == count else json.dumps(safe, ensure_ascii=False)
                )
            except ValueError, RecursionError:
                # The stored text is still readable; it is never evaluated as code.
                formats[name] = "unrecognized_payload"
                columns[name] = value
        elif isinstance(value, bytes):
            try:
                parsed = json.loads(value)
                count = len(omitted)
                safe = redact(parsed, name, omitted)
                raw = (
                    value
                    if len(omitted) == count
                    else json.dumps(safe, ensure_ascii=False).encode()
                )
                columns[name] = {"encoding": "base64", "data": base64.b64encode(raw).decode()}
            except ValueError, RecursionError, UnicodeError:
                formats[name] = "opaque_blob"
                columns[name] = {"encoding": "base64", "data": base64.b64encode(value).decode()}
        else:
            columns[name] = value
    result = {
        "rowid": row["_history_rowid"],
        "columns": columns,
        "redacted_fields": omitted,
        "payload_formats": formats,
        "raw_byte_copy": False,
    }
    return (json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


class HistoryReader:
    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def connection(self) -> Iterator[tuple[sqlite3.Connection, int]]:
        if not self.path.is_file():
            raise RouteError("history_store_not_found")
        db = None
        try:
            db = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if not 0 <= version <= 15:
                raise RouteError("unsupported_history_schema")
            db.execute("BEGIN")
            yield db, version
        except sqlite3.Error as error:
            raise RouteError("history_read_unavailable") from error
        finally:
            if db is not None:
                db.close()

    @staticmethod
    def present(db: sqlite3.Connection) -> set[str]:
        return {
            r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        } & TABLES

    def tables(self) -> dict[str, object]:
        with self.connection() as (db, version):
            rows = [
                {"name": name, "rows": db.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]}
                for name in sorted(self.present(db))
            ]
            return {
                "schema_version": version,
                "tables": rows,
                "read_only": True,
                "migrations_performed": False,
            }

    def export(
        self, table: str, *, cursor: str | None = None, limit: int = 20, max_bytes: int = 65536
    ) -> dict[str, object]:
        if (
            table not in TABLES
            or type(limit) is not int
            or not 1 <= limit <= 100
            or type(max_bytes) is not int
            or not 1024 <= max_bytes <= 65536
        ):
            raise RouteError("invalid_input")
        with self.connection() as (db, version):
            if table not in self.present(db):
                raise RouteError("history_table_not_present")
            stat = self.path.stat()
            known = self.present(db)
            store = (
                db.execute("SELECT store_id FROM hub_meta WHERE id=1").fetchone()
                if "hub_meta" in known
                else None
            )
            identity = {
                "path": str(self.path.resolve()),
                "schema": version,
                "table": table,
                "file_id": [stat.st_dev, stat.st_ino],
                "store_id": store[0] if store else None,
                "schema_cookie": db.execute("PRAGMA schema_version").fetchone()[0],
            }
            upper = db.execute(f'SELECT COALESCE(MAX(rowid),0) FROM "{table}"').fetchone()[0]
            rowid = db.execute(f'SELECT COALESCE(MIN(rowid),0) FROM "{table}"').fetchone()[0]
            offset, expected = 0, None
            if cursor is not None:
                try:
                    if len(cursor) > 4096:
                        raise ValueError()
                    token = json.loads(base64.urlsafe_b64decode(cursor.encode()))
                    if not isinstance(token, dict) or token.get("identity") != identity:
                        raise ValueError()
                    rowid, offset, bound, expected = (
                        token[k] for k in ("rowid", "offset", "upper", "row_hash")
                    )
                    if (
                        any(type(x) is not int for x in (rowid, offset, bound))
                        or not 0 <= offset <= 2**63 - 1
                        or not -(2**63) <= rowid <= 2**63 - 1
                        or not -(2**63) <= bound <= upper
                        or rowid > bound + 1
                    ):
                        raise ValueError()
                    if expected is not None and (
                        not isinstance(expected, str)
                        or re.fullmatch(r"[a-f0-9]{64}", expected) is None
                    ):
                        raise ValueError()
                    if offset and expected is None:
                        raise ValueError()
                    upper = bound
                except ValueError, KeyError, TypeError, UnicodeError:
                    raise RouteError("invalid_cursor") from None
            text: list[str] = []
            remaining, scanned, after = max_bytes, 0, None
            for row in db.execute(
                f'SELECT rowid AS _history_rowid,* FROM "{table}" '
                "WHERE rowid>=? AND rowid<=? ORDER BY rowid",
                (rowid, upper),
            ):
                raw = row_document(table, row)
                actual = digest(raw)
                if offset > len(raw) or expected is not None and expected != actual:
                    raise RouteError("cursor_snapshot_changed")
                try:
                    raw[:offset].decode("utf-8", errors="strict")
                except UnicodeDecodeError:
                    raise RouteError("invalid_cursor") from None
                end = min(len(raw), offset + remaining)
                while end > offset:
                    try:
                        part = raw[offset:end].decode("utf-8")
                        break
                    except UnicodeDecodeError:
                        end -= 1
                else:
                    part = ""
                text.append(part)
                remaining -= end - offset
                scanned += 1
                current = row["_history_rowid"]
                if end < len(raw):
                    after = {
                        "identity": identity,
                        "rowid": current,
                        "offset": end,
                        "upper": upper,
                        "row_hash": actual,
                    }
                    break
                offset, expected = 0, None
                if remaining == 0 or scanned >= limit:
                    if current < upper:
                        after = {
                            "identity": identity,
                            "rowid": current + 1,
                            "offset": 0,
                            "upper": upper,
                            "row_hash": None,
                        }
                    break
            if scanned == 0 and offset:
                raise RouteError("cursor_snapshot_changed")
            return {
                "table": table,
                "schema_version": version,
                "encoding": "utf-8-ndjson",
                "text": "".join(text),
                "complete": after is None,
                "next_cursor": base64.urlsafe_b64encode(json.dumps(after).encode()).decode()
                if after
                else None,
                "returned_bytes": max_bytes - remaining,
                "read_only": True,
                "migrations_performed": False,
                "raw_byte_copy": False,
                "consistency": "bounded_rowid_window",
            }
