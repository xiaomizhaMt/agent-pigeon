"""Exact bridge controls with issued-response evidence; user messages never match."""

import json
import re
import shlex
from collections import defaultdict

from agent_context_hub.domain.archive import RecordInfo, SnapshotManifest
from agent_context_hub.domain.controls import (
    MESSAGE_OPERATIONS,
    READ_OPERATIONS,
    ControlCandidate,
    ControlTicket,
)
from agent_context_hub.domain.models import RecordKind

from .control_tickets import canonical, command_digest, digest
from .receipts import codex_read_index
from .records import obj, strict_json
from .sync_context import at, origin

OPERATIONS = (
    READ_OPERATIONS
    | MESSAGE_OPERATIONS
    | frozenset(
        (
            "status",
            "pairs",
            "candidates",
            "list_sessions",
            "scan",
            "sync",
            "ack",
            "offer_page",
            "offer",
            "link",
            "archive",
            "archive_source",
        )
    )
)
MCP_PREFIXES = (
    "mcp__agent_context_hub__",
    "mcp__agent-context-hub__",
    "mcp__agent_context_hub_b__",
    "mcp__agent-context-hub-b__",
)


def operation(name: object, namespace: object = None) -> str | None:
    if not isinstance(name, str):
        return None
    for prefix in MCP_PREFIXES:
        if name.startswith(prefix) and name[len(prefix) :] in OPERATIONS:
            return name[len(prefix) :]
    if namespace in tuple(p.removesuffix("__") for p in MCP_PREFIXES) and name in OPERATIONS:
        return name
    return None


def equivalent(left: object, right: object) -> bool:
    first, second = canonical(left), canonical(right)
    return first is not None and second is not None and first == second


def unwrap(value: object) -> dict[str, object] | None:
    if isinstance(value, list):
        blocks = [obj(b) for b in value]
        if not all(
            b.get("type") in ("text", "input_text", "output_text")
            and isinstance(b.get("text"), str)
            for b in blocks
        ):
            return None
        texts = [str(b["text"]) for b in blocks]
        if len(texts) == 2 and re.fullmatch(
            r"Script completed\.?\s*Wall time[: ]+[0-9.]+ seconds\s*Output:\s*", texts[0]
        ):
            texts = texts[1:]
        return unwrap("".join(texts))
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError, RecursionError:
            return None
    data = obj(value)
    if "_ach_control" in data:
        return data
    if (
        "content" in data
        and set(data)
        <= {
            "content",
            "isError",
            "is_error",
            "structuredContent",
            "structured_content",
            "resultType",
            "result_type",
        }
        and data.get("isError", False) is False
        and data.get("is_error", False) is False
        and all(data[key] == "complete" for key in ("resultType", "result_type") if key in data)
    ):
        result = unwrap(data["content"])
        structured = data.get("structuredContent", data.get("structured_content", result))
        return result if equivalent(structured, result) else None
    if (
        set(data)
        <= {
            "chunk_id",
            "wall_time_seconds",
            "exit_code",
            "output",
            "original_token_count",
            "session_id",
        }
        and type(data.get("exit_code")) is int
        and data["exit_code"] == 0
        and data.get("session_id") is None
        and isinstance(data.get("output"), str)
    ):
        return unwrap(data["output"])
    return None


def script_call(script: str) -> tuple[str, dict[str, object], str | None] | None:
    # One direct call and one output. No arbitrary prelude, shell composition, or hidden work.
    matched = re.fullmatch(
        r"(?:const )?result\s*=\s*await tools\.([a-zA-Z0-9_]+)\((\{.*\})\);\s*"
        r"text\(result(\.output)?\);\n?",
        script,
        flags=re.DOTALL,
    )
    if matched is None:
        return None
    try:
        arguments = obj(json.loads(matched[2]))
    except ValueError, RecursionError:
        return None
    op = operation(matched[1])
    if op is not None and matched[3] is None:
        return op, arguments, None
    if (
        matched[1] == "exec_command"
        and set(arguments)
        <= {"cmd", "workdir", "max_output_tokens", "yield_time_ms", "login", "shell"}
        and isinstance(arguments.get("cmd"), str)
    ):
        return "", {}, str(arguments["cmd"])
    return None


class NativeControls:
    def __init__(self, prefix: tuple[str, ...]) -> None:
        self.prefix = prefix

    def commands(self, op: str, args: dict[str, object]) -> tuple[str, ...]:
        argv: tuple[str, ...]
        if op in ("status", "pairs", "candidates") and not args:
            argv = (op,)
        elif op == "list_sessions" and not args:
            argv = ("sources",)
        elif op == "scan" and not args:
            argv = ("scan",)
        elif op == "sync" and set(args) == {"pair_id", "side"}:
            argv = ("sync", str(args["pair_id"]), "--to", str(args["side"]))
        elif op == "ack" and set(args) == {"delivery_id"}:
            argv = ("ack", str(args["delivery_id"]))
        elif op == "archive" and set(args) == {"path"}:
            argv = ("archive", str(args["path"]))
        elif op == "archive_source" and set(args) == {"source_key"}:
            argv = ("archive-source", str(args["source_key"]))
        elif op == "read_delivery" and set(args) == {"delivery_id", "index", "target_session"}:
            argv = (
                "read-delivery",
                str(args["delivery_id"]),
                "--index",
                str(args["index"]),
                "--target-session",
                str(args["target_session"]),
            )
        elif op == "read" and set(args) == {"snapshot_id", "ordinal", "sha256", "offset", "limit"}:
            pointer = (
                "ach://"
                + str(args["snapshot_id"])
                + "/records/"
                + str(args["ordinal"])
                + "/"
                + str(args["sha256"])
            )
            argv = ("read", pointer, "--offset", str(args["offset"]), "--limit", str(args["limit"]))
        elif op == "read_session" and set(args) == {
            "snapshot_id",
            "branch",
            "next_index",
            "byte_offset",
            "limit",
        }:
            argv = (
                "read-session",
                str(args["snapshot_id"]),
                "--branch",
                str(args["branch"]),
                "--limit",
                str(args["limit"]),
            )
            if args["next_index"] or args["byte_offset"]:
                cursor = {
                    k: args[k] for k in ("snapshot_id", "branch", "next_index", "byte_offset")
                }
                argv += ("--cursor", json.dumps(cursor, ensure_ascii=False))
        elif op == "search" and set(args) == {"snapshot_id", "query", "branch", "cursor", "limit"}:
            argv = (
                "search",
                str(args["query"]),
                "--source",
                str(args["snapshot_id"]),
                "--branch",
                str(args["branch"]),
                "--limit",
                str(args["limit"]),
            )
            if args["cursor"] is not None:
                argv += ("--cursor", json.dumps(args["cursor"], ensure_ascii=False))
        elif op == "link" and set(args) == {
            "left_snapshot",
            "right_snapshot",
            "left_branch",
            "right_branch",
        }:
            argv = ("link", str(args["left_snapshot"]), str(args["right_snapshot"]))
            for side in ("left", "right"):
                if args[side + "_branch"] is not None:
                    argv += ("--" + side + "-branch", str(args[side + "_branch"]))
        else:
            return ()
        full = (*self.prefix, *argv)
        ps = "& " + " ".join("'" + item.replace("'", "''") + "'" for item in full)
        bash = shlex.join(full)
        return ps, ps + "\n", bash, bash + "\n"

    def candidates(
        self, manifest: SnapshotManifest, records: tuple[tuple[RecordInfo, bytes], ...]
    ) -> tuple[ControlCandidate, ...]:
        calls: dict[
            str, list[tuple[RecordInfo, str, tuple[str, dict[str, object], str | None] | None]]
        ] = defaultdict(list)
        results: dict[str, list[tuple[RecordInfo, str, object]]] = defaultdict(list)
        for record, raw in records:
            if (
                record.position.end > manifest.evidence.complete_end
                or "source_output_truncated" in record.issues
            ):
                continue
            try:
                value = strict_json(raw)
            except ValueError, RecursionError:
                continue
            for part in record.parts:
                if not part.call_id or part.pointer == "/toolUseResult":
                    continue
                if part.kind not in (RecordKind.TOOL_CALL, RecordKind.TOOL_RESULT):
                    continue
                field = at(value, part.pointer)
                data = obj(field)
                if part.kind == RecordKind.TOOL_RESULT:
                    if data.get("is_error") is True or data.get("truncated") is True:
                        continue
                    output = (
                        data.get("content", field)
                        if manifest.source.source_format == "claude"
                        else field
                    )
                    results[part.call_id].append((record, part.pointer, output))
                    continue
                parsed: tuple[str, dict[str, object], str | None] | None = None
                arguments = (
                    data.get("input")
                    if manifest.source.source_format == "claude"
                    else data.get("arguments")
                )
                if isinstance(arguments, str):
                    try:
                        arguments = json.loads(arguments)
                    except ValueError, RecursionError:
                        arguments = None
                op = operation(data.get("name"), data.get("namespace"))
                if (
                    manifest.source.source_format == "codex"
                    and "namespace" in data
                    and data["namespace"]
                    not in ("functions", "mcp__agent_context_hub", "mcp__agent-context-hub")
                ):
                    op = None
                if op is not None and isinstance(arguments, dict):
                    parsed = (op, obj(arguments), None)
                elif (
                    data.get("name") == "Bash"
                    and isinstance(arguments, dict)
                    and set(arguments) <= {"command", "description", "timeout", "run_in_background"}
                    and isinstance(arguments.get("command"), str)
                    and not arguments.get("run_in_background")
                ):
                    parsed = ("", {}, str(arguments["command"]))
                elif (
                    data.get("type") == "custom_tool_call"
                    and data.get("name") == "exec"
                    and isinstance(data.get("input"), str)
                    and codex_read_index(data, {str(data["input"]): 0}) == 0
                ):
                    parsed = script_call(str(data["input"]))
                calls[part.call_id].append((record, part.pointer, parsed))
        found = []
        for call_id, entries in calls.items():
            outputs = results.get(call_id, [])
            if len(entries) != 1 or len(outputs) != 1 or entries[0][2] is None:
                continue
            call, call_pointer, parsed = entries[0]
            result, result_pointer, output = outputs[0]
            if result.ordinal <= call.ordinal:
                continue
            body = unwrap(output)
            if body is None:
                continue
            marker = obj(body.get("_ach_control"))
            if (
                set(marker) != {"format", "control_id"}
                or marker.get("format") != "ach.control/1"
                or not isinstance(marker.get("control_id"), str)
            ):
                continue
            assert parsed is not None
            op, args, command = parsed
            found.append(
                ControlCandidate(
                    str(marker["control_id"]),
                    "cli" if command else "mcp",
                    op,
                    args,
                    {k: v for k, v in body.items() if k != "_ach_control"},
                    origin(manifest, call, call_pointer),
                    origin(manifest, result, result_pointer),
                    command,
                )
            )
        return tuple(found)

    def matches(self, candidate: ControlCandidate, ticket: ControlTicket) -> bool:
        if ticket.format_version not in (1, 2) or ticket.normalization_version != 1:
            return False
        same_result = (
            digest(candidate.result) is not None
            and digest(candidate.result) == ticket.result_sha256
            if ticket.format_version == 2
            else equivalent(candidate.result, ticket.result)
        )
        if candidate.transport != ticket.transport or not same_result:
            return False
        if candidate.transport == "cli":
            if ticket.format_version == 2:
                try:
                    return candidate.command is not None and (
                        command_digest(candidate.command) in ticket.command_sha256
                    )
                except UnicodeError:
                    return False
            return candidate.command is not None and candidate.command in ticket.command_variants
        arguments = dict(candidate.arguments)
        if candidate.operation == "offer_page":
            arguments.setdefault("start", 0)
            arguments.setdefault("limit", 16)
        defaults: dict[str, dict[str, object]] = {
            "dispatch_task": {"context_refs": [], "wait_seconds": 40},
            "await_reply": {"seconds": 40},
            "read_reply": {"cursor": None, "limit": 16384},
            "read_session": {"branch": "all", "next_index": 0, "byte_offset": 0, "limit": 20},
            "read": {"offset": 0, "limit": 65536},
            "search": {"branch": "all", "cursor": None, "limit": 20},
        }
        for key, value in defaults.get(candidate.operation, {}).items():
            arguments.setdefault(key, value)
        same_arguments = (
            digest(arguments) is not None and digest(arguments) == ticket.arguments_sha256
            if ticket.format_version == 2
            else equivalent(arguments, ticket.arguments)
        )
        return candidate.operation == ticket.operation and same_arguments

    def read_results(
        self, manifest: SnapshotManifest, records: tuple[tuple[RecordInfo, bytes], ...]
    ) -> frozenset[str]:
        calls: set[str] = set()
        results: list[tuple[str, str]] = []
        for record, raw in records:
            try:
                value = strict_json(raw)
            except ValueError, RecursionError:
                continue
            for part in record.parts:
                if not part.call_id or part.pointer == "/toolUseResult":
                    continue
                if part.kind == RecordKind.TOOL_CALL:
                    data = obj(at(value, part.pointer))
                    op = operation(data.get("name"), data.get("namespace"))
                    if data.get("name") == "exec" and isinstance(data.get("input"), str):
                        parsed = script_call(str(data["input"]))
                        op = parsed[0] if parsed else op
                    if op in READ_OPERATIONS:
                        calls.add(part.call_id)
                elif part.kind == RecordKind.TOOL_RESULT:
                    results.append((part.call_id, origin(manifest, record, part.pointer)))
        return frozenset(value for call, value in results if call in calls)
