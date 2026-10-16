"""Read-only scope/activation loader. This module never enables or installs anything."""

import hashlib
import json
from pathlib import Path

from pydantic import TypeAdapter

from agent_context_hub.adapters.message_tasks import canonical
from agent_context_hub.domain.errors import ErrorCode as E
from agent_context_hub.domain.errors import HubError
from agent_context_hub.domain.message_acceptance import MessageAcceptance
from agent_context_hub.domain.message_tasks import DispatchInput, MessageTask
from agent_context_hub.domain.messaging import CodexCaller, native_uuid
from agent_context_hub.domain.messaging_peers import ReceiverSnapshot

from .claude_peer import checked_path
from .codec import number
from .paths import StoreLayout
from .primitives import SystemClock


def load_acceptance(path: Path, expected: str, layout: StoreLayout) -> MessageAcceptance:
    try:
        if not path.is_absolute():
            raise ValueError("absolute")
        checked_path(path)
        raw = path.read_bytes()
        if len(raw) > 65536 or hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError("hash")
        value = TypeAdapter(MessageAcceptance).validate_json(raw, strict=True, extra="forbid")
        if (
            Path(value.store).resolve() != layout.root
            or not Path(value.activation_file).is_absolute()
        ):
            raise ValueError("store")
        for case in value.cases:
            if hashlib.sha256(case.task_body.encode("utf-8")).hexdigest() != case.task_sha256:
                raise ValueError("body")
        return value
    except (OSError, ValueError, TypeError, HubError) as exc:
        raise HubError(E.CONFIGURATION) from exc


class AcceptancePolicy:
    def __init__(self, plan: MessageAcceptance, plan_sha256: str) -> None:
        self.plan, self.plan_sha256 = plan, plan_sha256
        self.clock = SystemClock()
        # Nonce and task text are not user approval. The operator must obtain approval
        # before creating the activation; this file merely bounds what can be executed.

    def _activation(self) -> dict[str, object] | None:
        try:
            path = checked_path(Path(self.plan.activation_file))
            raw = path.read_bytes()
            if len(raw) > 8192:
                return None
            value = json.loads(raw)
            if (
                not isinstance(value, dict)
                or set(value)
                != {
                    "format",
                    "run_id",
                    "plan_sha256",
                    "enabled",
                    "not_before",
                    "expires_at",
                    "binding_id",
                }
                or value["format"] != "ach.b14.activation/1"
                or value["run_id"] != self.plan.run_id
                or value["plan_sha256"] != self.plan_sha256
                or value["enabled"] is not True
            ):
                return None
            if not native_uuid(value["binding_id"]):
                return None
            start, end = value["not_before"], value["expires_at"]
            if (
                type(start) not in (int, float)
                or type(end) not in (int, float)
                or not 0 < end - start <= self.plan.max_window_seconds
                or not start <= self.clock.now() < end
            ):
                return None
            return value
        except OSError, ValueError, TypeError, HubError:
            return None

    def enabled(self) -> bool:
        return self._activation() is not None

    def deadline(self) -> float | None:
        value = self._activation()
        return number(value["expires_at"]) if value is not None else None

    def scope(self) -> str:
        return "acceptance_only:" + self.plan.run_id

    def validate(
        self,
        caller: CodexCaller,
        value: DispatchInput,
        receiver: ReceiverSnapshot,
        sender_project_id: str,
    ) -> None:
        activation = self._activation()
        if activation is None:
            raise HubError(E.MESSAGE_DISPATCH_DISABLED)
        if caller.thread_id != self.plan.sender_thread_id:
            raise HubError(E.CALLER_NOT_BOUND)
        case = next((c for c in self.plan.cases if c.request_key == value.request_key), None)
        if (
            case is None
            or value.task_body != case.task_body
            or value.context_refs
            or value.binding_id != activation["binding_id"]
        ):
            raise HubError(E.INVALID_INPUT)
        if (
            (receiver.peer.actor_id, receiver.peer.native_id, receiver.peer.project_id)
            != (
                self.plan.receiver_desktop_id,
                self.plan.receiver_native_id,
                self.plan.receiver_project_id,
            )
            or sender_project_id != self.plan.sender_project_id
            or receiver.runtime.versions != self.plan.claude_versions
        ):
            raise HubError(E.RUNTIME_IDENTITY_CHANGED)
        if receiver.permission.mode != self.plan.expected_permission_mode:
            raise HubError(E.RUNTIME_IDENTITY_UNVERIFIED)

    def validate_task(self, task: MessageTask) -> None:
        self.validate(task.receipt.caller, task.input, task.receiver, task.sender.project_id)

    def body_fingerprint(self) -> str:
        return hashlib.sha256(
            canonical([(c.request_key, c.task_sha256) for c in self.plan.cases])
        ).hexdigest()
