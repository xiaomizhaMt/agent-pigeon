"""One bounded native operation. Imported code is inert; credentials stay in this tree."""

import ctypes
import json
import os
import sys
import threading
import time
from ctypes import wintypes as w
from pathlib import Path

from pydantic import TypeAdapter

from agent_context_hub.adapters.codex_host_protocol import CodexHostProtocol
from agent_context_hub.adapters.message_rounds import obj
from agent_context_hub.adapters.native_rejections import NativeRejection
from agent_context_hub.adapters.route_envelope import canonical, digest
from agent_context_hub.domain.message_routes import (
    MAX_MESSAGE_BYTES,
    ReplyNotice,
    RouteError,
    RouteSession,
    RouteTask,
)
from agent_context_hub.domain.messaging import native_uuid

from .claude_message_worker import WindowsMessagePipe
from .claude_peer import claude_chain
from .codex_host import DesktopPipe, image_path, verify_profile
from .compatibility import verify_worker_qualification
from .json_fields import JsonFields
from .native_trust import trust_identity
from .qualified_worker import generation_profile, verify_pipe_owner, verify_ticket
from .route_directory import codex_round_status
from .route_profiles import RouteProfiles, verify_claude_profile
from .route_sources import records
from .windows_process import ancestry


def claude_send(
    session: RouteSession,
    value: RouteTask | ReplyNotice,
    profile: RouteProfiles,
    secrets: dict[str, str],
    expected_parent: int,
    instance: dict[str, object],
) -> dict[str, object]:
    if not profile.claude_qualified:
        raise RouteError("native_route_unverified")
    chain = ancestry(os.getpid())
    if len(chain) != 4 or chain[1].pid != expected_parent or os.getppid() != expected_parent:
        raise RouteError("receiver_identity_unverified")
    _, cli, desktop = claude_chain(chain[1:])
    registry = Path.home() / ".claude/sessions" / (str(cli.pid) + ".json")
    with registry.open("rb") as stream:
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise RouteError("receiver_identity_unverified")
    data = obj(json.loads(raw))
    if (
        data.get("sessionId") != session.native_id
        or data.get("hostSessionId") != session.actor_id
        or secrets.get("CLAUDE_CODE_SESSION_ID") != session.native_id
        or secrets.get("CLAUDE_CODE_HOST_SESSION_ID") != session.actor_id
        or (data.get("version"), cli.version, desktop.version) not in profile.claude_versions
        or generation_profile(profile)
        and (type(data.get("peerProtocol")) is not int or data.get("peerProtocol") != 1)
        or data.get("messagingSocketPath") != secrets.get("CLAUDE_CODE_MESSAGING_SOCKET")
        or not secrets.get("CLAUDE_CODE_MESSAGING_TOKEN")
    ):
        raise RouteError("receiver_identity_unverified")
    mode = value.mode if isinstance(value, RouteTask) else "queue"
    if mode == "insert" and data.get("status") == "idle":
        mode = "queue"
    required_status = "idle" if mode == "queue" else "busy"
    if data.get("status") != required_status:
        raise RouteError("receiver_state_changed")
    envelope = value.envelope
    if digest(envelope.body.encode()) != envelope.body_sha256:
        raise RouteError("message_evidence_changed")
    frame = {
        "msgV": 1,
        "msg_id": envelope.message_id,
        "uuid": envelope.message_id,
        "type": "user",
        "message": {"role": "user", "content": envelope.body},
        "priority": "next",
    }
    encoded = (canonical(frame) + "\n").encode()
    if len(encoded) > MAX_MESSAGE_BYTES:
        raise RouteError("message_too_large")
    records(session, value.anchor)
    attempted = False
    pipe = WindowsMessagePipe(secrets["CLAUDE_CODE_MESSAGING_SOCKET"])
    try:
        pipe.api.GetNamedPipeServerProcessId.argtypes = [w.HANDLE, ctypes.POINTER(w.ULONG)]
        pipe.api.GetNamedPipeServerProcessId.restype = w.BOOL
        owner = w.ULONG()
        if (
            not pipe.api.GetNamedPipeServerProcessId(pipe.handle, ctypes.byref(owner))
            or owner.value != cli.pid
        ):
            raise RouteError("native_pipe_owner_changed")
        pipe.write(
            (
                canonical({"type": "auth", "token": secrets["CLAUDE_CODE_MESSAGING_TOKEN"]}) + "\n"
            ).encode()
        )
        if not pipe.auth_open():
            raise RouteError("native_rejected")
        with registry.open("rb") as stream:
            latest = obj(json.loads(stream.read(65537)))
        if (
            latest.get("status") != required_status
            or latest.get("sessionId") != session.native_id
            or latest.get("hostSessionId") != session.actor_id
        ):
            raise RouteError("receiver_state_changed")
        if value.permit_at is None or not 0 <= time.time() - value.permit_at <= 3:
            raise RouteError("permit_expired")
        verify_instance(instance)
        verify_ticket(instance, profile, session, value)
        verify_worker_qualification(profile.compatibility_path, profile.compatibility_sha256)
        attempted = True
        pipe.write(encoded)
        return {"state": "write_unconfirmed", "reason": None}
    except Exception as error:
        return {
            "state": "unknown" if attempted else "not_sent",
            "reason": error.code if isinstance(error, RouteError) else "native_io_failed",
        }
    finally:
        pipe.close()


def verify_instance(packet: dict[str, object]) -> None:
    instance_id = packet.get("service_instance_id")
    if not isinstance(instance_id, str) or not native_uuid(instance_id):
        raise RouteError("service_instance_changed")
    runtime_path = packet.get("service_runtime")
    if not isinstance(runtime_path, str):
        raise RouteError("service_instance_changed")
    path = Path(runtime_path)
    if (
        not path.is_absolute()
        or path.name != "runtime.json"
        or any(p.is_symlink() or p.is_junction() for p in (path, *path.parents))
    ):
        raise RouteError("service_instance_changed")
    with path.open("rb") as stream:
        runtime_raw = stream.read(16385)
    if len(runtime_raw) > 16384 or JsonFields(runtime_raw.decode()).root.get(
        "instance_id"
    ) != packet.get("service_instance_id"):
        raise RouteError("service_instance_changed")


def execute(packet: dict[str, object], secrets: dict[str, str]) -> dict[str, object]:
    verify_instance(packet)
    profile = TypeAdapter(RouteProfiles).validate_json(
        json.dumps(packet.get("profile")), strict=True, extra="forbid"
    )
    session = TypeAdapter(RouteSession).validate_json(
        json.dumps(packet.get("session")), strict=True, extra="forbid"
    )
    action = packet.get("action")
    if action in ("send", "wake"):
        verify_worker_qualification(profile.compatibility_path, profile.compatibility_sha256)
    if action == "wake":
        verify_ticket(packet, profile, session)
        qualified = (
            profile.codex_qualified if session.endpoint == "codex" else profile.claude_qualified
        )
        if not qualified:
            raise RouteError("native_route_unverified")
        uri = (
            "codex://threads/" + session.actor_id
            if session.endpoint == "codex"
            else "claude://code/continue?session=" + session.actor_id
        )
        if os.name != "nt":
            raise RouteError("wake_unavailable")
        if session.endpoint == "codex":
            verify_profile(profile)
        elif not generation_profile(profile):
            verify_claude_profile(profile)
        verify_instance(packet)
        verify_worker_qualification(profile.compatibility_path, profile.compatibility_sha256)
        verify_ticket(packet, profile, session)
        os.startfile(uri)
        return {"state": "waking", "reason": None}
    value: RouteTask | ReplyNotice | None = None
    if action == "send":
        model = (
            TypeAdapter(ReplyNotice)
            if packet.get("notification") is True
            else TypeAdapter(RouteTask)
        )
        value = model.validate_json(json.dumps(packet.get("item")), strict=True, extra="forbid")
        expected = value.recipient if isinstance(value, ReplyNotice) else value.receiver
        if (
            expected != session
            or value.permit_id is None
            or value.permit_at is None
            or not 0 <= time.time() - value.permit_at <= 3
        ):
            raise RouteError("permit_expired")
        verify_ticket(packet, profile, session, value)
        if session.endpoint == "claude":
            parent = packet.get("parent_pid")
            if type(parent) is not int:
                raise RouteError("receiver_identity_unverified")
            return claude_send(session, value, profile, secrets, parent, packet)
    if session.endpoint != "codex" or action not in ("status", "send"):
        raise RouteError("native_method_not_allowed")
    pipe = DesktopPipe(profile)
    protocol = CodexHostProtocol(pipe)
    try:
        protocol.initialize()
        owner = protocol.owner(session.actor_id)
        status = codex_round_status(session, ended_by_restart=pipe.ended_by_restart)
        if action == "status":
            path = image_path(pipe.owner.pid)
            return {
                "state": status,
                "reason": None,
                "native_owner": {
                    "path": path,
                    "pid": pipe.owner.pid,
                    "started_at": pipe.owner.started_at,
                    "identity": trust_identity(Path(path)),
                    "version": pipe.owner.version,
                },
            }
        assert value is not None
        mode = value.mode if isinstance(value, RouteTask) else "queue"
        if mode == "insert" and status == "running_idle":
            mode = "queue"
        if status != ("running_idle" if mode == "queue" else "running_busy"):
            raise RouteError("receiver_state_changed")
        records(session, value.anchor)
        pipe.verify_generation()
        if value.permit_at is None or not 0 <= time.time() - value.permit_at <= 3:
            raise RouteError("permit_expired")
        verify_instance(packet)
        verify_worker_qualification(profile.compatibility_path, profile.compatibility_sha256)
        ticket = verify_ticket(packet, profile, session, value)
        if ticket is not None:
            verify_pipe_owner(ticket, pipe.owner.pid, image_path(pipe.owner.pid))
        protocol.send(session.actor_id, value.envelope, mode, owner)
        return {"state": "write_unconfirmed", "reason": None}
    except RouteError as error:
        if action == "status" and error.code == "native_owner_unavailable":
            return {"state": "not_running", "reason": error.code}
        result: dict[str, object] = {
            "state": "unknown" if protocol.attempted else "not_sent",
            "reason": error.code,
        }
        if isinstance(error, NativeRejection):
            result["native_rejection"] = error.diagnostic
        return result
    except Exception:
        return {
            "state": "unknown" if protocol.attempted else "not_sent",
            "reason": "native_io_failed",
        }
    finally:
        pipe.close()


def main() -> int:
    # Only owned child lifetime is limited. No inherited secret is printed or persisted.
    secret_names = (
        "CLAUDE_CODE_MESSAGING_TOKEN",
        "CLAUDE_CODE_MESSAGING_SOCKET",
        "CLAUDE_CODE_SESSION_ID",
        "CLAUDE_CODE_HOST_SESSION_ID",
    )
    secrets = {key: os.environ.pop(key, "") for key in secret_names}
    timer = threading.Timer(5, lambda: os._exit(124))
    timer.daemon = True
    timer.start()
    try:
        raw = sys.stdin.buffer.read(65537)
        if len(raw) > 65536:
            raise RouteError("native_frame_limit")
        result = execute(obj(json.loads(raw)), secrets)
    except Exception as error:
        result = {
            "state": "not_sent",
            "reason": error.code if isinstance(error, RouteError) else "worker_preflight_failed",
        }
    finally:
        secrets.clear()
        timer.cancel()
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
