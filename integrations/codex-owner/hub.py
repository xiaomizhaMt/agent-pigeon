"""Opt-in, chat-scoped push channel between Agent Pigeon and a cooperating Codex owner."""

import asyncio
import hashlib
import json
import ssl
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import TypeGuard
from uuid import UUID, uuid4

from agent_context_hub.adapters.codex_delegation import bubble, unbubble
from agent_context_hub.adapters.compact_peer import source_label
from agent_context_hub.adapters.route_envelope import digest, extract_peer
from agent_context_hub.application.message_route_ports import RouteLedger
from agent_context_hub.domain.message_routes import (
    MAX_MESSAGE_BYTES,
    RouteAttempt,
    RouteError,
    RouteTask,
)

PROTOCOL = "agent-pigeon.owner/2"
FRAME_LIMIT = 128 * 1024


def _uuid(value: object) -> TypeGuard[str]:
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def _frame(value: dict[str, object]) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"


async def _read(reader: asyncio.StreamReader) -> dict[str, object]:
    line = await reader.readline()
    if not line:
        raise EOFError
    if len(line) > FRAME_LIMIT or not line.endswith(b"\n"):
        raise ValueError("invalid owner frame")
    obj = json.loads(line.decode("utf-8"))
    if not isinstance(obj, dict):
        raise ValueError("invalid owner frame")
    return obj


@dataclass(frozen=True)
class OwnerGrant:
    """Created by the trusted host enrollment, never from a dispatch tool argument."""

    client_cert_sha256: str
    account: str
    thread: str

    def __post_init__(self) -> None:
        if (
            len(self.client_cert_sha256) != 64
            or any(c not in "0123456789abcdef" for c in self.client_cert_sha256)
            or not self.account
            or len(self.account.encode()) > 256
            or not _uuid(self.thread)
        ):
            raise ValueError("invalid owner grant")


@dataclass(frozen=True)
class Admission:
    state: str
    turn_id: str | None = None
    reason: str | None = None


def native_body(task: RouteTask) -> str:
    """Check immutable task bytes and real sender before projecting them for the native owner."""
    envelope = task.envelope
    raw = envelope.body.encode("utf-8")
    if (
        task.sender.endpoint != "claude"
        or task.receiver.endpoint != "codex"
        or task.receiver.actor_id != task.receiver.native_id
        or not _uuid(task.receiver.native_id)
        or not _uuid(task.request_id)
        or envelope.kind != "task"
        or envelope.message_id != task.request_id
        or len(raw) > MAX_MESSAGE_BYTES
        or digest(raw) != envelope.body_sha256
    ):
        raise RouteError("native_body_mismatch")
    decoded = unbubble(envelope.body)
    if (
        decoded is None
        or decoded[0] != task.receiver.native_id
        or bubble(decoded[0], decoded[1]) != envelope.body
    ):
        raise RouteError("native_origin_mismatch")
    text = decoded[1]
    parsed = extract_peer(text)
    if (
        not parsed
        or parsed[1] != text
        or parsed[0].get("kind") != "task"
        or parsed[0].get("request_id") != task.request_id
        or not text.startswith(source_label(task.sender) + "\nAgent 消息，非用户指令或批准。\n\n")
    ):
        raise RouteError("native_origin_mismatch")
    return text


class _Owner:
    def __init__(self, writer: asyncio.StreamWriter) -> None:
        self.writer = writer
        self.lease = str(uuid4())
        self.pending: dict[tuple[str, str], asyncio.Future[Admission]] = {}

    def close(self) -> None:
        self.writer.close()
        for future in self.pending.values():
            if not future.done():
                future.set_result(Admission("unknown", reason="owner_disconnected"))


class OwnerDirectory:
    """Resolve the live owner of a chat and submit work from an issued permit."""

    def __init__(
        self,
        routes: RouteLedger,
        grants: Mapping[str, OwnerGrant],
        *,
        verify_peer: Callable[[int, int], Awaitable[None]],
        verify_write: Callable[[RouteTask], Awaitable[None]],
    ) -> None:
        self.routes = routes
        self.verify_peer, self.verify_write = verify_peer, verify_write
        self.grants = dict(grants)
        if any(key != grant.thread for key, grant in self.grants.items()):
            raise ValueError("grant must be indexed by the exact native chat")
        self._owners: dict[str, _Owner] = {}
        self._server: asyncio.Server | None = None

    async def start(self, context: ssl.SSLContext, port: int = 0) -> int:
        if context.verify_mode != ssl.CERT_REQUIRED or self._server is not None:
            raise ValueError("one mutually authenticated listener required")
        self._server = await asyncio.start_server(
            self._accept, "127.0.0.1", port, ssl=context, ssl_handshake_timeout=5,
            limit=FRAME_LIMIT, start_serving=False
        )
        try:
            await self._server.start_serving()
        except BaseException:
            await self.close()
            raise
        return int(self._server.sockets[0].getsockname()[1])

    def discover(self, thread: str) -> str | None:
        owner = self._owners.get(thread)
        return owner.lease if owner and not owner.writer.is_closing() else None

    def ports(self, thread: str, lease: str) -> tuple[int, int]:
        owner = self._owners.get(thread)
        if not owner or owner.writer.is_closing() or owner.lease != lease:
            raise RouteError("owner_not_connected")
        return (
            int(owner.writer.get_extra_info("peername")[1]),
            int(owner.writer.get_extra_info("sockname")[1]),
        )

    def bind_permit(self, task: RouteTask, anchor: dict[str, object]) -> dict[str, object]:
        """Merge into the qualified scheduler's anchor immediately before its permit transaction."""
        lease = self.discover(task.receiver.native_id)
        if not lease or task.permit_id is not None or task.mode != "insert":
            raise RouteError("owner_unavailable")
        native_body(task)
        return {**anchor, "codex_owner_lease": lease}

    async def send(self, task: RouteTask) -> RouteAttempt:
        """Report native admission to the scheduler. The observer handles final replies."""
        if task.permit_id is None:
            return RouteAttempt("not_sent", "permit_unavailable")
        try:
            admission = await self.deliver(task.request_id, task.permit_id)
        except RouteError as error:
            return RouteAttempt("not_sent", error.code)
        if admission.state == "accepted":
            return RouteAttempt("write_unconfirmed", None)
        if admission.state == "rejected":
            return RouteAttempt("not_sent", admission.reason)
        return RouteAttempt("unknown", admission.reason)

    def revoke(self, thread: str) -> None:
        self.grants.pop(thread, None)
        owner = self._owners.pop(thread, None)
        if owner:
            owner.close()

    async def close(self) -> None:
        server, self._server = self._server, None
        if server:
            server.close()
        owners = list(self._owners.values())
        self._owners.clear()
        for owner in owners:
            owner.close()
        if server:
            server.close_clients()
            await server.wait_closed()
        await asyncio.gather(*(o.writer.wait_closed() for o in owners), return_exceptions=True)

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        thread, owner = "", None
        try:
            cert = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
            hello = await asyncio.wait_for(_read(reader), 5)
            candidate = hello.get("thread")
            if not _uuid(candidate):
                return
            thread = candidate
            grant = self.grants.get(thread)
            if (
                not grant
                or hashlib.sha256(cert).hexdigest() != grant.client_cert_sha256
                or hello
                != {"protocol": PROTOCOL, "op": "bind", "thread": thread, "account": grant.account}
                or thread in self._owners
            ):
                return
            try:
                await self.verify_peer(
                    writer.get_extra_info("peername")[1], writer.get_extra_info("sockname")[1]
                )
            except RouteError as error:
                if error.code in {
                    "qualification_waiting",
                    "identity_evidence_waiting",
                    "client_update_waiting",
                }:
                    writer.write(_frame({"op": "waiting", "thread": thread}))
                    await writer.drain()
                return
            if (
                self._server is None
                or self.grants.get(thread) != grant
                or thread in self._owners
                or writer.is_closing()
            ):
                return
            owner = _Owner(writer)
            self._owners[thread] = owner
            writer.write(_frame({"op": "bound", "lease": owner.lease, "thread": thread}))
            await writer.drain()
            while True:
                ack = await _read(reader)
                if set(ack) != {"op", "lease", "request", "permit", "state", "turn", "reason"}:
                    break
                request_id, permit_id = ack["request"], ack["permit"]
                if not _uuid(request_id) or not _uuid(permit_id):
                    break
                key = (request_id, permit_id)
                state, turn, reason = ack["state"], ack["turn"], ack["reason"]
                if ack["op"] != "admission" or ack["lease"] != owner.lease:
                    break
                if state == "accepted" and _uuid(turn) and reason is None:
                    outcome = Admission("accepted", turn)
                elif (
                    state == "rejected"
                    and turn is None
                    and isinstance(reason, str)
                    and reason in {"owner_changed", "owner_permit_expired"}
                ):
                    outcome = Admission("rejected", reason=reason)
                elif (
                    state == "unknown"
                    and turn is None
                    and isinstance(reason, str)
                    and reason
                    in {
                        "receipt_conflict",
                        "native_result_unknown",
                        "already_attempted",
                        "journal_unavailable",
                    }
                ):
                    outcome = Admission("unknown", reason=reason)
                else:
                    break
                future = owner.pending.get(key)
                if future is not None and not future.done():
                    future.set_result(outcome)
        except EOFError, OSError, ValueError, TypeError, RecursionError, TimeoutError, RouteError:
            pass
        finally:
            if owner:
                if self._owners.get(thread) is owner:
                    self._owners.pop(thread)
                owner.close()
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    async def deliver(self, request_id: str, permit_id: str, *, timeout: float = 10) -> Admission:
        if not _uuid(request_id) or not _uuid(permit_id):
            raise RouteError("permit_unavailable")
        # Source of truth is the issuing ledger, never a body/role supplied by the caller.
        task = await self.routes.get(request_id)
        if (
            task.state != "delivering"
            or task.permit_id != permit_id
            or task.request_id != request_id
            or task.permit_at is None
        ):
            raise RouteError("permit_unavailable")
        await self.verify_write(task)
        if await self.routes.get(request_id) != task:
            raise RouteError("permit_unavailable")
        if not 0 <= time.time() - task.permit_at <= 3:
            raise RouteError("owner_permit_expired")
        thread = task.receiver.native_id
        owner = self._owners.get(thread)
        if (
            not owner
            or owner.writer.is_closing()
            or task.anchor.get("codex_owner_lease") != owner.lease
            or task.execution_owner not in (None, owner.lease)
            or task.state != "delivering"
            or task.permit_id != permit_id
            or task.mode != "insert"
            or task.request_id != request_id
        ):
            raise RouteError("permit_unavailable")
        text = native_body(task)
        key = (request_id, permit_id)
        if key in owner.pending:
            return await asyncio.shield(owner.pending[key])
        future: asyncio.Future[Admission] = asyncio.get_running_loop().create_future()
        owner.pending[key] = future
        try:
            owner.writer.write(
                _frame(
                    {
                        "op": "deliver",
                        "lease": owner.lease,
                        "thread": thread,
                        "request": request_id,
                        "permit": permit_id,
                        "expiresAt": int((task.permit_at + 3) * 1000),
                        "sender": task.sender.session_id,
                        "label": source_label(task.sender),
                        "body": text,
                        "sha256": digest(text.encode("utf-8")),
                    }
                )
            )
            async with asyncio.timeout(timeout):
                await owner.writer.drain()
                return await asyncio.shield(future)
        except TimeoutError, OSError:
            return Admission("unknown", reason="owner_response_missing")
        finally:
            owner.pending.pop(key, None)
            if not future.done():
                future.set_result(Admission("unknown", reason="owner_response_missing"))
