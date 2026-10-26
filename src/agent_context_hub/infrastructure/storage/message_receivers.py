"""Ephemeral receiver registration, tied to this Hub instance and an OS-verified client."""

import hashlib
import hmac
import json
from dataclasses import asdict

from pydantic import TypeAdapter

from agent_context_hub.domain.message_routes import ReceiverLeaseV2, RouteError
from agent_context_hub.infrastructure.runtime.presence_diagnostics import PresenceDiagnostics

from .sqlite import SqliteState

LEASE = TypeAdapter(ReceiverLeaseV2)


class MessageReceivers:
    def __init__(self, state: SqliteState, instance_id: str) -> None:
        self.state, self.instance_id = state, instance_id
        self.diagnostics = PresenceDiagnostics(state.layout)

    async def put(self, lease: ReceiverLeaseV2) -> None:
        if lease.instance_id != self.instance_id:
            raise RouteError("service_instance_changed")
        await self.state._run(
            lambda: self.state._db().execute(
                "INSERT INTO messaging_receiver_runtime VALUES(?,?,?,?,?) ON CONFLICT(session_id) "
                "DO UPDATE SET instance_id=excluded.instance_id,expires_at=excluded.expires_at,"
                "lease_hash=excluded.lease_hash,payload=excluded.payload",
                (
                    lease.session.session_id,
                    lease.instance_id,
                    lease.expires_at,
                    lease.lease_hash,
                    json.dumps(asdict(lease), ensure_ascii=False),
                ),
            )
        )
        await self.diagnostics.record(lease.session.actor_id, None)

    async def get(self, session_id: str, now: float) -> ReceiverLeaseV2 | None:
        def read() -> ReceiverLeaseV2 | None:
            row = (
                self.state._db()
                .execute(
                    "SELECT payload FROM messaging_receiver_runtime WHERE session_id=?",
                    (session_id,),
                )
                .fetchone()
            )
            if row is None:
                return None
            value = LEASE.validate_json(row[0], strict=True, extra="forbid")
            if value.instance_id != self.instance_id or value.expires_at < now:
                return None
            return value

        return await self.state._run(read)

    async def authenticate(
        self,
        session_id: str,
        boot_id: str,
        secret_hex: str,
        now: float,
    ) -> ReceiverLeaseV2:
        lease = await self.get(session_id, now)
        try:
            secret = bytes.fromhex(secret_hex)
        except ValueError:
            raise RouteError("receiver_lease_unverified") from None
        if (
            lease is None
            or lease.boot_id != boot_id
            or len(secret) != 32
            or not hmac.compare_digest(hashlib.sha256(secret).hexdigest(), lease.lease_hash)
        ):
            raise RouteError("receiver_lease_unverified")
        return lease
