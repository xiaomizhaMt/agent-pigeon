"""A stdlib-only normalized UserPromptSubmit entry. Native installation is not enabled in P1."""

import json
import sys
import time
import uuid
from dataclasses import replace
from pathlib import Path

from agent_context_hub.domain.gating import GateContext, GateDecision, TitleState, evaluate_gate
from agent_context_hub.domain.models import ProjectKey
from agent_context_hub.infrastructure.runtime.codec import identity, mapping, string
from agent_context_hub.infrastructure.runtime.files import atomic_write, json_bytes
from agent_context_hub.infrastructure.runtime.offline import is_paused
from agent_context_hub.infrastructure.runtime.paths import StoreLayout, normalized_project
from agent_context_hub.infrastructure.storage.index import FileGateIndex

MAX_INPUT_BYTES = 16 * 1024 * 1024


def render_result(
    layout: StoreLayout, context: GateContext, raw: bytes, prompt: str
) -> dict[str, object] | None:
    try:
        store = mapping(json.loads(layout.child("identity.json").read_text(encoding="utf-8")))
        store_id = string(store["store_id"])
        snapshot = FileGateIndex(layout).read()
        stable = ProjectKey("client-folder:" + context.project)
        if not any(p.project == context.project for p in snapshot.projects) and any(
            p.project == stable for p in snapshot.projects
        ):
            # --project names the configured installation folder, not a log's moving cwd.
            context = replace(context, project=stable)
        decision = evaluate_gate(context, snapshot, now=time.time(), store_id=store_id)
    except Exception:
        decision = GateDecision(not context.enabled_scope, "index_unknown")
    result: dict[str, object] | None = None
    if not decision.allowed:
        draft_id = uuid.uuid4().hex
        try:
            layout.child("drafts").mkdir(exist_ok=True)
            layout.child("tmp").mkdir(exist_ok=True)
            atomic_write(
                layout,
                layout.child("drafts", draft_id + ".json"),
                json_bytes(
                    {
                        "format_version": 1,
                        "draft_id": draft_id,
                        "project": context.project,
                        "prompt": prompt,
                        "raw_event_utf8": raw.decode("utf-8", errors="strict"),
                        "saved_at": time.time(),
                        "reason": decision.reason,
                    }
                ),
            )
            saved = f"原文已保存，草稿编号 {draft_id}。"
        except Exception:
            saved = "原文未保存，请保留客户端中的输入。"
        result = {
            "decision": "block",
            "reason": f"上下文状态需要核对（{decision.reason}）。{saved}",
        }
    try:
        with layout.child("logs", "hook.jsonl").open("ab") as output:
            output.write(json_bytes({"event": "gate", "allowed": decision.allowed}))
    except Exception:
        pass
    return result


def run(layout: StoreLayout, project: Path, *, enabled_scope: bool) -> int:
    if not enabled_scope:
        return 0
    result: dict[str, object] | None
    try:
        if is_paused(layout, project):
            return 0
        raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
        if len(raw) > MAX_INPUT_BYTES:
            raise ValueError("input_too_large")
        data = mapping(json.loads(raw.decode("utf-8", errors="strict")))
        if data.get("hook_event_name") != "UserPromptSubmit":
            sys.stderr.buffer.write(json_bytes({"code": "unsupported_hook_event"}))
            return 1
        if data.get("format_version") != 1:
            raise ValueError("unsupported_event")
        native = None if data.get("identity") is None else identity(data["identity"])
        title = data.get("title")
        context = GateContext(
            normalized_project(str(project)),
            native,
            TitleState(string(data["title_state"])),
            None if title is None else string(title),
            enabled_scope=True,
        )
        result = render_result(layout, context, raw, string(data["prompt"]))
    except Exception:
        result = {
            "decision": "block",
            "reason": "无法读取上下文状态或输入格式。原文未保存，请保留客户端中的输入。",
        }
    if result is not None:
        sys.stdout.buffer.write(json_bytes(result))
        sys.stdout.buffer.flush()
    return 0
