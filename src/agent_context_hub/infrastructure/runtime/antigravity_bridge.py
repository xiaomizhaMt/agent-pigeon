"""Authorized Google Desktop MCP callers and a single-use, local sidecar mailbox."""

import asyncio
import hashlib
import json
import os
import sys
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from agent_context_hub.domain.endpoints import ANTIGRAVITY
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.message_routes import (
    CallerOrigin,
    NativeRoute,
    RouteAttempt,
    RouteError,
    RouteObservation,
    RouteSession,
    RouteTask,
    session_key,
)
from agent_context_hub.endpoints.antigravity import evidence
from agent_context_hub.endpoints.antigravity.reader import (
    NAME,
    AntigravityRecords,
    Metadata,
    project_key,
    scope_tag,
)

from .codex_host import image_path
from .native_trust import signature_facts, trust_identity
from .windows_process import ancestry, connection_owner, process_info, process_sid


def native_paths() -> tuple[Path, Path]:
    app = Path(os.environ["LOCALAPPDATA"]) / "Programs/antigravity/Antigravity.exe"
    return app, app.parent / "resources/bin/language_server.exe"


def _check_process(pid: int, started: int, path: Path) -> None:
    if (
        process_info(pid).started_at != started
        or Path(image_path(pid)) != path
        or process_sid(pid) != process_sid(os.getpid())
    ):
        raise RouteError("runtime_identity_unverified")


class AppIdentity:
    def __init__(self) -> None:
        self._facts: dict[str, dict[str, Any]] = {}

    def verify(self, port: int, server_port: int) -> dict[str, Any]:
        pid = connection_owner(port, server_port)
        chain = ancestry(pid)
        runtime = Path(sys.executable).resolve()
        python = runtime.parent / "python.exe"
        if len(chain) < 3 or Path(image_path(pid)) != python:
            raise RouteError("caller_identity_unverified")
        app, ls = native_paths()
        roles: dict[str, Any] = {}
        for name, path in (("cli", ls), ("desktop", app)):
            step = next((i for i, proc in enumerate(chain) if proc.name == path.name.lower()), -1)
            if step < 1:
                raise RouteError("caller_identity_unverified")
            process = chain[step]
            chain = chain[step:]
            _check_process(process.pid, process.started_at, path)
            key = os.path.normcase(str(path))
            fact = self._facts.get(key)
            if not fact or fact["identity"] != trust_identity(path):
                fact = signature_facts([path])[key]
                if (
                    fact.get("status") != "Valid"
                    or fact.get("kind") != "Authenticode"
                    or fact.get("organization") != "Google LLC"
                    or fact.get("common_name") != "Google LLC"
                ):
                    raise RouteError("native_publisher_unverified")
                self._facts[key] = fact
            roles[name] = {**fact, "pid": process.pid, "started_at": process.started_at}
        owner = process_info(pid)
        if connection_owner(port, server_port) != pid:
            raise RouteError("runtime_identity_unverified")
        _check_process(pid, owner.started_at, python)
        return {
            "endpoint": NAME,
            "owner": {"path": str(python), "pid": pid, "started_at": owner.started_at},
            **roles,
        }


def verify_live(proof: dict[str, Any]) -> None:
    if proof.get("endpoint") != NAME:
        raise RouteError("runtime_identity_unverified")
    try:
        for key in ("owner", "cli", "desktop"):
            fact = proof[key]
            path = Path(fact["path"])
            _check_process(fact["pid"], fact["started_at"], path)
            if key != "owner" and trust_identity(path) != fact["identity"]:
                raise RouteError("native_process_identity_unverified")
    except (KeyError, TypeError, OSError) as exc:
        raise RouteError("runtime_identity_unverified") from exc


@dataclass
class Work:
    request: dict[str, object]
    result: asyncio.Future[str]
    owner: dict[str, Any]
    issued: bool = False


class AntigravityBridge:
    name = NAME

    def __init__(self, provider: AntigravityRecords, port: int) -> None:
        self.provider, self.port = provider, port
        self.identity = AppIdentity()
        self.owner: dict[str, Any] | None = None
        self.last_seen = self.last_call = 0.0
        self._work: Work | None = None
        self._signal = asyncio.Event()
        self._messages: dict[str, float] = {}

    def _session(self, key: str, meta: Metadata | None = None) -> RouteSession:
        try:
            meta = meta or self.provider.metadata(key)
            if meta.key != key:
                raise RouteError("session_identity_unverified")
            path = self.provider.path(key)
            stat = path.stat()
            if path.is_symlink() or path.is_junction() or not path.is_file():
                raise RouteError("session_identity_unverified")
            generation = hashlib.sha256(
                json.dumps(
                    [key, stat.st_dev, stat.st_ino, meta.project, meta.directory],
                ).encode()
            ).hexdigest()
            return RouteSession(
                session_key(NAME, key),
                NAME,
                key,
                key,
                project_key(meta.project),
                meta.directory,
                generation,
                str(path),
                meta.title,
                meta.last,
                runtime_status=_status(meta),
                project_kind="project" if meta.project and meta.directory else "projectless",
            )
        except HubError as exc:
            if exc.code == ErrorCode.SOURCE_UNSTABLE:
                raise RouteError("antigravity_source_busy") from exc
            raise RouteError("antigravity_" + exc.code.value) from exc
        except (OSError, ValueError) as exc:
            raise RouteError("antigravity_source_unavailable") from exc

    async def identify(self, key: str) -> RouteSession:
        return await asyncio.to_thread(self._session, key)

    async def sessions(self) -> tuple[RouteSession, ...]:
        def discover() -> tuple[RouteSession, ...]:
            result = []
            try:
                items = self.provider.inventory()
            except (OSError, HubError):
                return ()  # Other clients remain available while this index is busy.
            for item in items:
                try:
                    result.append(self._session(item.key, item))
                except RouteError:
                    continue
            return tuple(result)

        return await asyncio.to_thread(discover)

    async def caller(
        self,
        port: int,
        metadata: dict[str, object],
        require_origin: bool,
    ) -> CallerOrigin:
        key = metadata.get("conversation_id")
        if not isinstance(key, str) or not self.provider.accepts_id(key):
            raise RouteError("caller_identity_unverified")
        proof = await asyncio.to_thread(self.identity.verify, port, self.port)
        session = await self.identify(key)
        try:
            if not require_origin:
                if self.provider.enabled == "all_local":
                    await asyncio.to_thread(evidence.verify_identity, session)
                self.last_call = time.monotonic()
                return CallerOrigin(session, "", "", "unknown")
            origin = await asyncio.to_thread(evidence.caller_origin, session)
            self.last_call = time.monotonic()
        except HubError as exc:
            if exc.code == ErrorCode.SOURCE_UNSTABLE:
                raise RouteError("antigravity_origin_busy") from exc
            raise RouteError("antigravity_origin_" + exc.code.value) from exc
        except OSError as exc:
            raise RouteError("antigravity_origin_io") from exc
        return replace(origin, runtime_identity=proof)

    def ready(self) -> bool:
        return self.owner is not None and time.monotonic() - self.last_seen < 12

    def capability(self, session: RouteSession) -> NativeRoute:
        ready = self.ready() and self.provider.accepts_id(session.actor_id)
        return NativeRoute(
            ANTIGRAVITY.route_id,
            "verified" if ready else "candidate",
            None if ready else "antigravity_sidecar_offline",
            ready,
            False,  # Busy insert is held at the Hub until idle.
            False,
            False,
        )

    def status(self) -> dict[str, object]:
        return {
            "identity": "ready" if self.last_call else "waiting",
            "receive": "ready" if self.ready() else "waiting",
            "wake": "unavailable",
            "reason": None if self.ready() else "antigravity_sidecar_offline",
        }

    def receiver_proof(self) -> dict[str, Any]:
        if not self.owner or not self.ready():
            raise RouteError("antigravity_sidecar_offline")
        verify_live(self.owner)
        return self.owner

    async def exchange(
        self,
        port: int,
        report: dict[str, object],
        authorized: bool,
        scope: str,
    ) -> dict[str, object]:
        if not self.provider.enabled or scope != scope_tag(self.provider.enabled):
            raise RouteError("antigravity_sidecar_scope_mismatch")
        proof = await asyncio.to_thread(self.identity.verify, port, self.port)
        if self.ready() and self.owner and self.owner["owner"] != proof["owner"]:
            try:
                verify_live(self.owner)
            except RouteError:
                self.owner = None
            else:
                raise RouteError("receiver_identity_unverified")
        self.owner, self.last_seen = proof, time.monotonic()
        job = self._work
        if report:
            if (
                job
                and job.issued
                and job.owner == proof["owner"]
                and not job.result.done()
                and report.get("nonce") == job.request["nonce"]
                and report.get("result") in ("ready", "accepted", "unknown", "not_sent")
            ):
                job.result.set_result(str(report["result"]))
            return {"action": "ack"}
        if not authorized:
            return {"action": "none"}
        try:
            await asyncio.wait_for(self._signal.wait(), 4)
        except TimeoutError:
            return {"action": "none"}
        job = self._work
        if (
            not job
            or job.issued
            or job.result.done()
            or self.owner != proof
            or job.owner != proof["owner"]
        ):
            return {"action": "none"}
        verify_live(proof)
        job.issued = True
        self._signal.clear()
        return job.request

    async def capture(self, session: RouteSession) -> dict[str, object]:
        try:
            nonce = await self.prepare(session)
            anchor = await asyncio.to_thread(evidence.capture, session)
            return {**anchor, "ag_prepare_nonce": nonce}
        except (OSError, HubError, ValueError) as exc:
            raise RouteError("antigravity_observation_waiting") from exc

    async def prepare(self, session: RouteSession) -> str:
        # Metadata goes through the signed sidecar before a single-use write is reserved.
        if self._work:
            raise RouteError("receiver_writing")
        proof = self.receiver_proof()
        nonce = uuid.uuid4().hex
        work = Work(
            {
                "action": "prepare",
                "nonce": nonce,
                "key": session.actor_id,
                "project": session.project_key,
            },
            asyncio.get_running_loop().create_future(),
            proof["owner"],
        )
        self._work = work
        self._signal.set()
        try:
            if await asyncio.wait_for(work.result, 8) != "ready":
                raise RouteError("antigravity_metadata_unverified")
            return nonce
        except TimeoutError as exc:
            raise RouteError("antigravity_preflight_timeout") from exc
        finally:
            self._signal.clear()
            self._work = None

    async def send(self, task: RouteTask, proof: dict[str, Any]) -> RouteAttempt:
        if self._work or self.receiver_proof()["owner"] != proof.get("owner"):
            return RouteAttempt("not_sent", "receiver_state_changed")
        dest = task.receiver
        current = await self.identify(dest.actor_id)
        if current.generation != dest.generation or current.runtime_status != "running_idle":
            return RouteAttempt("not_sent", "receiver_state_changed")
        if not task.permit_at or not task.permit_id or not 0 <= time.time() - task.permit_at < 3:
            return RouteAttempt("not_sent", "permit_expired")
        if await asyncio.to_thread(evidence.capture, current) != {
            k: task.anchor.get(k) for k in ("trajectory", "last", "generation", "boundary")
        }:
            return RouteAttempt("not_sent", "source_generation_changed")
        work = Work(
            {
                "action": "deliver",
                "prepare_nonce": task.anchor["ag_prepare_nonce"],
                "nonce": uuid.uuid4().hex,
                "deadline": task.permit_at + 3,
                "key": current.actor_id,
                "project": current.project_key,
                "body": task.envelope.body,
                "sha256": task.envelope.body_sha256,
                "request": task.request_id,
            },
            asyncio.get_running_loop().create_future(),
            proof["owner"],
        )
        self._work = work
        self._signal.set()
        try:
            result = await asyncio.wait_for(work.result, 10)
            if result == "accepted":
                return RouteAttempt("write_unconfirmed")
            if result == "not_sent":
                return RouteAttempt("not_sent", "antigravity_preflight_failed")
            return RouteAttempt("unknown", "antigravity_result_unknown")
        except TimeoutError:
            if not work.issued:
                return RouteAttempt("not_sent", "antigravity_sidecar_offline")
            return RouteAttempt("unknown", "antigravity_result_unknown")
        finally:
            self._signal.clear()
            self._work = None

    async def observe(self, task: RouteTask) -> RouteObservation:
        now = time.monotonic()
        if self._messages.get(task.request_id, 0) > now:
            return RouteObservation(
                task.request_id,
                task.state,
                task.reason,
                task.native_round,
                task.native_input,
                task.actual_mode,
            )
        try:
            current = await self.identify(task.receiver.actor_id)
            if current.generation != task.receiver.generation:
                raise RouteError("source_generation_changed")
            result = await asyncio.to_thread(evidence.observe, self.provider, task)
            if result.final and current.runtime_status != "running_idle":
                result = replace(
                    result, state="awaiting_reply", final=None, reason="native_end_pending"
                )
            if result.final:
                self._messages.pop(task.request_id, None)
                return result
            self._messages[task.request_id] = now + (4 if task.state == "unknown" else 0.65)
            if task.permit_at and time.time() - task.permit_at > 45 and not result.native_input:
                return RouteObservation(task.request_id, "unknown", "native_input_missing")
            return result
        except (OSError, HubError, RouteError, ValueError) as exc:
            transient = (
                isinstance(exc, HubError)
                and exc.code == ErrorCode.SOURCE_UNSTABLE
                or isinstance(exc, RouteError)
                and exc.code == "antigravity_source_busy"
            )
            if transient:
                self._messages[task.request_id] = now + 0.85
                return RouteObservation(
                    task.request_id,
                    task.state,
                    "antigravity_observation_waiting",
                    task.native_round,
                    task.native_input,
                    task.actual_mode,
                )
            self._messages[task.request_id] = now + 4
            return RouteObservation(
                task.request_id,
                "unknown",
                exc.code if isinstance(exc, RouteError) else "antigravity_observation_waiting",
                task.native_round,
                task.native_input,
                task.actual_mode,
            )


def _status(meta: Metadata) -> str:
    if meta.status == "CASCADE_RUN_STATUS_IDLE":
        return "running_idle"
    if meta.status in ("CASCADE_RUN_STATUS_RUNNING", "pending"):
        return "running_busy"
    return "unknown"
