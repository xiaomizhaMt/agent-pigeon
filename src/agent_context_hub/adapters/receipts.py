"""Recognize native tool evidence, never acknowledgements embedded in ordinary messages."""

import hashlib
import re

from agent_context_hub.domain.archive import RecordInfo, RecordPointer, SnapshotManifest
from agent_context_hub.domain.models import RecordKind
from agent_context_hub.domain.sync import Delivery, NativeReceipt

from .records import obj, strict_json
from .sync_context import encoded, origin, read_lines


def output_matches(value: object, expected: str) -> bool:
    # The fixed Get-Content command prints one transport newline after the envelope.
    # Never strip whitespace from the encoded history itself, or accept arbitrary extra output.
    def stdout_matches(text: str) -> bool:
        return text in (expected, expected + "\r\n", expected + "\n")

    if isinstance(value, str):
        return stdout_matches(value)
    if not isinstance(value, list) or not value:
        return False
    texts = []
    for block in value:
        block = obj(block)
        if block.get("type") not in ("text", "input_text", "output_text") or not isinstance(
            block.get("text"), str
        ):
            return False
        texts.append(str(block["text"]))
    if stdout_matches("".join(texts)):
        return True
    # Observed code-mode runtime wrapper; arbitrary extra output is NOT discarded.
    if len(texts) == 2 and stdout_matches(texts[1]):
        return (
            re.fullmatch(
                r"Script completed\.?\s*Wall time[: ]+[0-9.]+ seconds\s*Output:\s*", texts[0]
            )
            is not None
        )
    return False


def codex_read_index(payload: dict[str, object], codes: dict[str, int]) -> int:
    """Match the known exec forms and at most one appended LF, never rewrite code."""
    script = payload.get("input")
    if (
        payload.get("type") != "custom_tool_call"
        or payload.get("name") != "exec"
        or not isinstance(script, str)
    ):
        return -1
    if payload.get("namespace") != "functions":
        # Observed Desktop serialization omits namespace entirely. This exception
        # requires its complete completed-call shape; null/other namespaces fail.
        metadata = obj(payload.get("internal_chat_message_metadata_passthrough"))
        if (
            set(payload)
            != {
                "type",
                "name",
                "input",
                "call_id",
                "id",
                "status",
                "internal_chat_message_metadata_passthrough",
            }
            or payload.get("status") != "completed"
            or any(
                not isinstance(payload.get(key), str) or not payload[key]
                for key in ("id", "call_id")
            )
            or set(metadata) != {"turn_id", "create_time"}
            or not isinstance(metadata.get("turn_id"), str)
            or not metadata["turn_id"]
            or type(metadata.get("create_time")) not in (int, float)
        ):
            return -1
    if script in codes:
        return codes[script]
    return codes.get(script[:-1], -1) if script.endswith("\n") else -1


class NativeReceipts:
    def extract(
        self,
        delivery: Delivery,
        manifest: SnapshotManifest,
        records: tuple[tuple[RecordInfo, bytes], ...],
        expected: tuple[bytes, ...],
    ) -> tuple[NativeReceipt, ...]:
        if (
            manifest.source.identity != delivery.target
            or manifest.source_generation != delivery.target_generation
        ):
            return ()
        values = [
            (r, strict_json(raw))
            for r, raw in records
            if any(p.kind in (RecordKind.TOOL_CALL, RecordKind.TOOL_RESULT) for p in r.parts)
        ]
        paths = {chunk.path: chunk.index for chunk in delivery.chunks}
        code = {chunk.read_code: chunk.index for chunk in delivery.chunks}
        calls: dict[str, list[tuple[RecordInfo, str, int]]] = {}
        results: dict[str, list[tuple[RecordInfo, str, object]]] = {}
        for record, value in values:
            if manifest.source.source_format == "claude":
                # Inherited fork records are not this target's evidence.
                if record.native_session_id != delivery.target.session_id:
                    continue
                blocks = obj(value.get("message")).get("content")
                if not isinstance(blocks, list):
                    continue
                for i, block_value in enumerate(blocks):
                    block = obj(block_value)
                    pointer = f"/message/content/{i}"
                    allowed = {p.kind for p in record.parts if p.pointer == pointer}
                    if block.get("type") == "tool_use" and value.get("type") == "assistant":
                        call_id = block.get("id")
                        if not isinstance(call_id, str):
                            continue
                        if RecordKind.TOOL_CALL not in allowed:
                            continue
                        # Duplicate IDs must not select just the recognized call.
                        index = -1
                        arguments = obj(block.get("input"))
                        path = arguments.get("file_path")
                        if (
                            block.get("name") == "Read"
                            and isinstance(path, str)
                            and set(arguments) == {"file_path"}
                        ):
                            index = paths.get(path, -1)
                        calls.setdefault(call_id, []).append((record, pointer, index))
                    elif block.get("type") == "tool_result" and value.get("type") == "user":
                        call_id = block.get("tool_use_id")
                        if RecordKind.TOOL_RESULT not in allowed:
                            continue
                        if isinstance(call_id, str) and block.get("is_error") is not True:
                            results.setdefault(call_id, []).append(
                                (record, pointer, block.get("content"))
                            )
            elif value.get("type") == "response_item":
                payload = obj(value.get("payload"))
                if not any(
                    p.kind in (RecordKind.TOOL_CALL, RecordKind.TOOL_RESULT) for p in record.parts
                ):
                    continue
                call_id = payload.get("call_id")
                if not isinstance(call_id, str) or not call_id:
                    continue
                if payload.get("type") in ("custom_tool_call", "function_call"):
                    index = codex_read_index(payload, code)
                    calls.setdefault(call_id, []).append((record, "/payload", index))
                elif (
                    payload.get("type") in ("custom_tool_call_output", "function_call_output")
                    and payload.get("truncated") is not True
                ):
                    results.setdefault(call_id, []).append(
                        (record, "/payload/output", payload.get("output"))
                    )
        receipts = []
        for call_id, candidates in calls.items():
            if len(candidates) != 1 or candidates[0][2] < 0:
                continue
            call, call_pointer, index = candidates[0]
            outputs = results.get(call_id, [])
            if len(outputs) != 1:
                continue  # Multiple records require a verified assembly contract.
            result, result_pointer, output_value = outputs[0]
            if result.ordinal <= call.ordinal:
                continue
            expected_text = expected[index].decode("utf-8", errors="strict")
            if manifest.source.source_format == "claude":
                matched = output_value == read_lines(expected_text)
            else:
                matched = output_matches(output_value, expected_text)
            if not matched:
                continue
            chunk = delivery.chunks[index]
            call_origin = origin(manifest, call, call_pointer)
            result_origin = origin(manifest, result, result_pointer)
            key = hashlib.sha256(
                encoded((delivery.delivery_id, call_id, call_origin, result_origin, index))
            ).hexdigest()
            receipts.append(
                NativeReceipt(
                    key,
                    delivery.delivery_id,
                    delivery.target,
                    manifest.snapshot_id,
                    call_id,
                    (call_origin,),
                    (result_origin,),
                    index,
                    chunk.span,
                    chunk.body.sha256,
                    (RecordPointer(manifest.snapshot_id, call.ordinal, call.sha256),),
                    (RecordPointer(manifest.snapshot_id, result.ordinal, result.sha256),),
                )
            )
        return tuple(receipts)
