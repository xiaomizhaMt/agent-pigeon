"""Opt-in Codex Desktop delivery using a pinned native relay client.

Only the Hub selects the executor and transport. The destination is an existing
local thread. The one-shot worker cannot request thread creation or approvals.
"""

import asyncio
import json
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_context_hub.adapters.codex_delegation import unbubble
from agent_context_hub.adapters.route_envelope import digest, extract_peer
from agent_context_hub.domain.message_routes import (
    MAX_MESSAGE_BYTES,
    RouteAttempt,
    RouteError,
    RouteSession,
    RouteTask,
)
from agent_context_hub.domain.messaging import native_uuid

from .native_versions import file_digest
from .route_sources import records
from .windows_process import ancestry, process_info

ROUTE = "codex_desktop_relay"
DRIVER = Path(__file__).with_suffix(".js")
PIN = "desktop_relay_v1"


@dataclass(frozen=True)
class DesktopRelay:
    node: Path
    client: Path
    node_sha256: str
    executor: str
    provider: str
    account: str | None = None

    @classmethod
    def parse(cls, settings: object) -> DesktopRelay | None:
        if settings is None:
            return None
        if not isinstance(settings, dict) or not all(
            isinstance(x, str) for x in settings.values()
        ):
            raise ValueError("messaging_codex_relay")
        keys = {"node", "client", "node_sha256", "executor", "provider"}
        if settings.get("provider") == "companion":
            keys.add("account")
        if set(settings) != keys:
            raise ValueError("messaging_codex_relay")
        return cls(
            Path(settings["node"]), Path(settings["client"]), settings["node_sha256"],
            settings["executor"], settings["provider"], settings.get("account"),
        )

    def __post_init__(self) -> None:
        if (
            not self.node.is_absolute() or not self.client.is_absolute()
            or self.node.name.casefold() != "node.exe"
            or not re.fullmatch("[0-9a-f]{64}", self.node_sha256)
            or not native_uuid(self.executor)
            or self.provider not in ("attached", "companion")
            or self.provider == "companion" and not re.fullmatch("[0-9a-f]{64}", self.account or "")
            or self.provider == "attached" and self.account is not None
        ):
            raise ValueError("messaging_codex_relay")

    @property
    def binding(self) -> str:
        # Bind the executor and operator-selected account before queuing, never via MCP args.
        return digest(json.dumps([self.provider, self.executor, self.account]).encode())

    def _call(self, action: str, target: str = "", **fields: object) -> dict[str, Any]:
        if os.name != "nt":
            raise RouteError("relay_platform_unavailable")
        if action not in ("probe", "status", "deliver"):
            raise RouteError("native_method_not_allowed")
        if action != "probe" and (not native_uuid(target) or target == self.executor):
            raise RouteError("relay_self_target")
        attempted = False
        try:
            if file_digest(self.node) != self.node_sha256:
                raise RouteError("relay_node_changed")
            for path in (self.node, self.client, DRIVER):
                if not path.exists() or path.resolve() != path:
                    raise RouteError("relay_client_changed")
            env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
            if self.provider == "attached":
                if (
                    os.environ.get("CODEX_THREAD_ID") != self.executor
                    or not os.environ.get("CODEX_APP_TOOLS_PIPE_PATH")
                ):
                    raise RouteError("relay_context_missing")
                for name in ("CODEX_THREAD_ID", "CODEX_APP_TOOLS_PIPE_PATH"):
                    env[name] = os.environ[name]
            packet = json.dumps({
                **fields, "action": action, "target": target, "provider": self.provider,
                "executor": self.executor, "account": self.account,
            }, ensure_ascii=False, allow_nan=False).encode()
            if len(packet) > 65536:
                raise RouteError("native_frame_limit")
            attempted = action == "deliver"
            result = subprocess.run(
                [str(self.node), "--permission", f"--allow-fs-read={self.client}",
                 f"--allow-fs-read={DRIVER}", str(DRIVER), str(self.client)],
                input=packet, cwd=str(DRIVER.parent), stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, timeout=8, env=env, check=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if len(result.stdout) > 1024:
                raise ValueError("oversize")
            value = json.loads(result.stdout)
            if not isinstance(value, dict):
                raise ValueError("schema")
            if value.get("state") == "not_sent":
                reason = value.get("reason")
                if isinstance(reason, str) and re.fullmatch(
                    "relay_[a-z_]+|receiver_state_changed|permit_expired", reason
                ):
                    raise RouteError(reason)
                raise ValueError("reason")
            if action != "probe" and value.get("target") != target:
                raise ValueError("target")
            return value
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            reason = "relay_result_unknown" if attempted else "relay_unavailable"
            raise RouteError(reason) from exc

    def qualify(self, snapshot: dict[str, Any]) -> None:
        """Only qualify this transport. Do not mark the removed follower API supported."""
        state = snapshot["endpoints"]["codex"]
        state["route"] = ROUTE
        state["wake"] = "unavailable"
        if state.get("identity") != "ready":
            return
        state["receive"] = "waiting"
        owners = {
            (item["desktop"]["pid"], item["desktop"]["started_at"]): item["desktop"]
            for item in snapshot.get("runtime_contexts", {}).get("codex", ())
            if item["desktop"]["identity"] == state["desktop"]["identity"]
        }
        try:
            state["relay_owner"] = _desktop_owner(owners)
            if self._call("probe").get("state") != "ready":
                raise RouteError("relay_unavailable")
        except RouteError as error:
            state["reason"] = error.code
            return
        state.update(receive="ready", reason=None, relay_binding=self.binding)

    def status(self, session: RouteSession) -> str:
        if session.endpoint != "codex" or session.actor_id != session.native_id:
            raise RouteError("relay_target_changed")
        state = self._call("status", session.actor_id).get("state")
        if state not in ("running_idle", "running_busy"):
            raise RouteError("relay_target_unavailable")
        return str(state)

    def check_task(self, task: RouteTask) -> str:
        bridge = unbubble(task.envelope.body)
        peer = extract_peer(task.envelope.body)
        if (
            task.receiver.endpoint != "codex"
            or task.receiver.actor_id != task.receiver.native_id
            or task.receiver.actor_id == self.executor
            or task.anchor.get(PIN) != self.binding
            or task.anchor.get("relay_source_id") != self.executor
            or bridge is None or bridge[0] != self.executor
            or peer is None or peer[0].get("request_id") != task.request_id
            or task.request_id != task.envelope.message_id
            or task.envelope.body_sha256 != digest(task.envelope.body.encode())
            or self.provider == "attached" and (
                task.sender.endpoint != "codex" or task.sender.actor_id != self.executor
            )
        ):
            raise RouteError("relay_binding_mismatch")
        if len(task.envelope.body.encode()) > MAX_MESSAGE_BYTES:
            raise RouteError("native_frame_limit")
        return bridge[1]

    def _deliver(self, task: RouteTask) -> RouteAttempt:
        payload = self.check_task(task)
        if (
            not task.permit_id or task.permit_at is None or task.state != "delivering"
            or not 0 <= time.time() - task.permit_at < 3
        ):
            raise RouteError("permit_expired")
        # Verify the exact same native file and prefix captured before issuing the permit.
        records(task.receiver, task.anchor)
        response = self._call(
            "deliver", task.receiver.actor_id, mode=task.mode, text=payload,
            expires=int((task.permit_at + 3) * 1000),
        )
        if response.get("state") != "write_unconfirmed":
            return RouteAttempt("unknown", "relay_result_unknown")
        # A successful application call contains only a thread ID.
        return RouteAttempt("write_unconfirmed")

    async def deliver(self, task: RouteTask) -> RouteAttempt:
        try:
            return await asyncio.to_thread(self._deliver, task)
        except RouteError as exc:
            if exc.code == "relay_result_unknown":
                return RouteAttempt("unknown", exc.code)
            return RouteAttempt("not_sent", exc.code)


def _desktop_owner(owners: dict[tuple[int, int], dict[str, Any]]) -> dict[str, Any]:
    """A packaged Desktop helper can be the direct parent of the App Server."""
    if not owners:
        raise RouteError("relay_owner_unverified")
    roots = set(owners)
    for key in owners:
        pid, started = key
        if process_info(pid).started_at != started:
            raise RouteError("relay_owner_unverified")
        if len(owners) > 1:
            branch = ancestry(pid)
            if not branch or branch[0].started_at != started:
                raise RouteError("relay_owner_unverified")
            if len(branch) > 1 and (branch[1].pid, branch[1].started_at) in owners:
                roots.remove(key)
    if len(roots) != 1:
        raise RouteError("relay_owner_unverified")
    return owners[roots.pop()]
