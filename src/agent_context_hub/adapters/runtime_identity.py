"""Recognize exact bridge-owned identity controls in Claude's native tool records."""

import json
import shlex
from collections.abc import Callable
from pathlib import Path
from uuid import UUID

from agent_context_hub.domain.archive import RecordInfo, SnapshotManifest
from agent_context_hub.domain.models import RecordKind
from agent_context_hub.domain.runtime_identity import ProbeEvidence, RuntimeProbe

from .records import obj, strict_json
from .sync_context import at, origin


def collect_claude_identity(get: Callable[[str], str | None]) -> dict[str, str | None]:
    # Do not enumerate, copy or log the environment. Invalid values are not echoed.
    host = get("CLAUDE_CODE_HOST_SESSION_ID")
    session = get("CLAUDE_CODE_SESSION_ID")
    try:
        if not host or not host.startswith("local_") or not session:
            raise ValueError("unavailable")
        UUID(host.removeprefix("local_"))
        UUID(session)
    except ValueError:
        return {"desktop_id": None, "log_id": None}
    return {"desktop_id": host, "log_id": session}


def probe_output(probe_id: str) -> str:
    return json.dumps(
        {"format": "ach.identity/1", "probe_id": probe_id, "reported": True}, separators=(",", ":")
    )


class ClaudeProbeCodec:
    def __init__(
        self, python: str, entry: tuple[str, ...], store: Path, *, frozen: bool = False
    ) -> None:
        self.prefix = (
            python.replace("\\", "/"),
            *(() if frozen else ("-B", "-X", "utf8", *entry)),
            "--store",
            store.as_posix(),
            "identity-observe",
        )

    def instruction(self, probe_id: str) -> tuple[str, str, str, str]:
        command = shlex.join((*self.prefix, probe_id))
        reply = f"ACH_IDENTITY_REPORTED {probe_id}"
        prompt = (
            f"这是 agent-context-hub 身份采集控制请求 {probe_id}。"
            "请只用 Bash 原样执行下面一条命令，不运行其他命令，不修改配置；"
            f"执行成功后只回复 {reply}。\n\n```sh\n{command}\n```"
        )
        return command, prompt, reply, probe_output(probe_id)

    def evidence(
        self,
        manifest: SnapshotManifest,
        records: tuple[tuple[RecordInfo, bytes], ...],
        probes: tuple[RuntimeProbe, ...],
    ) -> tuple[ProbeEvidence, ...]:
        found = []
        values = []
        for record, raw in records:
            if record.position.end > manifest.evidence.complete_end:
                continue
            try:
                values.append((record, strict_json(raw)))
            except ValueError, RecursionError:
                continue  # The archive/projection retains and blocks malformed source records.
        for probe in probes:
            if (
                probe.state == "issued"
                or manifest.source.identity != probe.target
                or manifest.source_generation != probe.source_generation
            ):
                continue
            eligible = [
                (r, v)
                for r, v in values
                if r.position.start >= probe.after_byte
                and r.native_session_id == probe.target.session_id
                and not r.sidechain
            ]
            calls: dict[str, list[tuple[RecordInfo, str, dict[str, object]]]] = {}
            results: dict[str, list[tuple[RecordInfo, str, dict[str, object]]]] = {}
            texts = []
            for record, value in eligible:
                role = value.get("type")
                if (
                    role not in ("user", "assistant")
                    or obj(value.get("message")).get("role") != role
                ):
                    continue
                for part in record.parts:
                    if part.pointer == "/toolUseResult":
                        continue
                    raw_part = at(value, part.pointer)
                    block = obj(raw_part)
                    if part.kind == RecordKind.TOOL_CALL and role == "assistant":
                        key = block.get("id")
                        if isinstance(key, str):
                            calls.setdefault(key, []).append((record, part.pointer, block))
                    elif part.kind == RecordKind.TOOL_RESULT and role == "user":
                        key = block.get("tool_use_id")
                        if isinstance(key, str):
                            results.setdefault(key, []).append((record, part.pointer, block))
                    elif part.kind in (RecordKind.USER, RecordKind.ASSISTANT):
                        text = raw_part if isinstance(raw_part, str) else block.get("text")
                        texts.append((record, part.pointer, role, text))
            matches = []
            for key, items in calls.items():
                output = results.get(key, [])
                if len(items) != 1 or len(output) != 1:
                    continue
                call, pointer, block = items[0]
                result, result_pointer, answer = output[0]
                args = obj(block.get("input"))
                if (
                    block.get("name") != "Bash"
                    or args.get("command") != probe.command
                    or set(args) - {"command", "description", "timeout"}
                    or result.ordinal <= call.ordinal
                    or answer.get("is_error") is True
                    or answer.get("content")
                    not in (probe.output, probe.output + "\n", probe.output + "\r\n")
                ):
                    continue
                matches.append((call, pointer, result, result_pointer))
            if len(matches) != 1:
                continue
            call, pointer, result, result_pointer = matches[0]
            keys = {origin(manifest, call, pointer), origin(manifest, result, result_pointer)}
            if any(p.pointer == "/toolUseResult" for p in result.parts):
                keys.add(origin(manifest, result, "/toolUseResult"))
            # Only exact generated controls adjacent to this verified tool exchange qualify.
            prompts = [
                (r, p)
                for r, p, role, text in texts
                if role == "user" and text == probe.prompt and r.ordinal < call.ordinal
            ]
            replies = [
                (r, p)
                for r, p, role, text in texts
                if role == "assistant" and text == probe.reply and r.ordinal > result.ordinal
            ]
            if len(prompts) == 1:
                keys.add(origin(manifest, *prompts[0]))
            if len(replies) == 1:
                keys.add(origin(manifest, *replies[0]))
            found.append(ProbeEvidence(probe.probe_id, frozenset(keys)))
        return tuple(found)
