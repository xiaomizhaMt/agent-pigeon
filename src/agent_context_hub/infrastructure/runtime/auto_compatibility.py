"""Shared active qualification, background native checks, endpoint-specific admission."""

import asyncio
import hashlib
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, cast

from agent_context_hub.adapters.qualification_ticket import signed_ticket
from agent_context_hub.adapters.version_numbers import same_version
from agent_context_hub.domain.endpoints import MESSAGE_ENDPOINTS
from agent_context_hub.domain.errors import HubError
from agent_context_hub.domain.message_routes import (
    PERMIT_CLAUDE_CLI,
    NativeRoute,
    ReceiverLeaseV2,
    ReplyNotice,
    RouteError,
    RouteSession,
    RouteTask,
)

from .antigravity_bridge import AntigravityBridge, verify_live
from .auto_native import NativeInspector, context_key, rules_from_binaries
from .b_state import source_command
from .compatibility import QualificationGuard
from .desktop_relay import ROUTE, DesktopRelay
from .files import atomic_write
from .generation_integrity import verify_code, verify_config
from .generation_projection import project_generation
from .native_trust import trust_identity, trusted_publisher
from .native_versions import file_digest
from .qualification_generations import (
    ANCHOR_KEY,
    Generation,
    GenerationStore,
    canonical_bytes,
    document,
    legacy_generation,
)
from .route_profiles import RouteProfiles


def same_file(fact: dict[str, Any]) -> bool:
    try:
        return bool(trust_identity(Path(fact["path"])) == fact["identity"])
    except OSError, RouteError:
        return False


class AutoQualificationGuard:
    def __init__(
        self,
        legacy: QualificationGuard,
        profile: RouteProfiles,
        secret: str,
        *,
        inspector_factory: Callable[..., NativeInspector] = NativeInspector,
        relay: DesktopRelay | None = None,
        extension: AntigravityBridge | None = None,
    ) -> None:
        self.legacy, self.layout, self.initial, self.secret = legacy, legacy.layout, profile, secret
        self.store = GenerationStore(self.layout)
        self.inspector_factory = inspector_factory
        self.relay = relay
        self.extension = extension
        self.inspector: NativeInspector | None = None
        self.active: Generation | None = None
        self.snapshot: dict[str, Any] = {}
        self.contexts: dict[str, dict[str, Any]] = {}
        self.sources: dict[tuple[str, str], dict[str, Any]] = {}
        self.offers: dict[tuple[str, str, str, str], tuple[float, str, RouteProfiles]] = {}
        self.circuits: dict[str, tuple[str, str]] = {}
        self._background: asyncio.Task[None] | None = None
        self._changed = asyncio.Event()
        self._lock = asyncio.Lock()
        self._integrity_lock = asyncio.Lock()
        self._good_pointer: str | None = None
        self._good_until = 0.0
        self._reason: str | None = "compatibility_unavailable"
        self._checked_at: float | None = None
        self._events: list[dict[str, Any]] = []
        self._origin_verified = False
        self._references: Callable[[], Any] | None = None
        self._last_notice: str | None = None
        try:
            self._events = document(self.layout.child("b-native-events.json"))["events"][-100:]
        except OSError, ValueError, KeyError, RouteError:
            pass
        try:
            saved = document(self.layout.child("b-upgrade-status.json"))
            for endpoint, item in saved.get("native_circuits", {}).items():
                if endpoint in ("codex", "claude") and len(item) == 2:
                    self.circuits[endpoint] = (str(item[0]), str(item[1]))
        except OSError, ValueError, KeyError, TypeError, RouteError:
            pass

    @property
    def enabled(self) -> bool:
        return self.active is not None

    def profile(self, session: RouteSession | None = None) -> RouteProfiles:
        if self.active is None:
            return self.initial
        profile = self.active.profile()
        if session is not None and session.endpoint == "claude":
            item = self.snapshot.get("sessions", {}).get(session.session_id, {})
            if item.get("identity") == "ready" and item.get("native_id") == session.native_id:
                proof = item["proof"]
                profile = replace(
                    profile,
                    claude_cli_path=proof["cli"]["path"],
                    claude_desktop_path=proof["desktop"]["path"],
                    claude_versions=(
                        (
                            item["registry_version"],
                            proof["cli"]["version"],
                            proof["desktop"]["version"],
                        ),
                    ),
                )
        return profile

    async def start(self) -> None:
        if self._background is None:
            self._background = asyncio.create_task(self._loop())

    async def close(self) -> None:
        if self._background is not None:
            self._background.cancel()
            with suppress(asyncio.CancelledError):
                await self._background
            self._background = None
        if self.relay is not None:
            await asyncio.to_thread(self.relay.close)

    async def _loop(self) -> None:
        retry = 1.0
        while True:
            self._changed.clear()
            try:
                await self.refresh()
                delay = 60.0 if self._reason is None else retry
                retry = 1.0 if self._reason is None else min(60.0, retry * 2)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                reason = getattr(error, "code", "identity_evidence_waiting")
                if reason in (
                    "code_changed",
                    "configuration_changed",
                    "compatibility_disabled",
                    "qualification_changed",
                    "configuration_path_unverified",
                ):
                    self._reason = str(reason)
                # Retain the last successful snapshot. Each actual operation still
                # verifies its endpoint/target. A new or replaced file cannot use it.
                delay, retry = retry, min(60.0, retry * 2)
            try:
                await asyncio.wait_for(self._changed.wait(), timeout=delay)
            except TimeoutError:
                pass

    async def _global(self, generation: Generation, *, full: bool = False) -> None:
        value = generation.value()
        if value.get("enabled") is not True:
            raise RouteError("compatibility_disabled")
        # Deliberately first: client updates can never approve modified product code/config.
        await asyncio.to_thread(verify_code, value, full=full)
        await asyncio.to_thread(verify_config, value, self.layout.child("config.json"))
        if self.relay is not None:
            config = await asyncio.to_thread(document, self.layout.child("config.json"))
            if DesktopRelay.parse(config.get("messaging_codex_relay")) != self.relay:
                raise RouteError("configuration_changed")
        if value.get("scheduler_required") is True and not self._origin_verified:
            from .windows_service import scheduler_origin

            await asyncio.to_thread(scheduler_origin)
            self._origin_verified = True

    async def check(self, *, fresh: bool = False) -> bool:
        async with self._integrity_lock:
            return await self._check_integrity(fresh)

    async def before_permit(self) -> bool:
        return await self.check(fresh=True)

    async def _check_integrity(self, fresh: bool) -> bool:
        try:
            token = self.store.token()
            if (
                not fresh
                and self._reason is None
                and token is not None
                and token == self._good_pointer
                and time.monotonic() < self._good_until
            ):
                return True
            current = self.store.current()
            if current is None:
                return await self.legacy.check()
            if self.active is None or current.identifier != self.active.identifier:
                # New pointer is not served with a stale in-memory capability snapshot.
                self.active, self.snapshot = current, {}
                self._changed.set()
            await self._global(current)
            if token != self.store.token() or self.active != current:
                self._changed.set()
                self._good_until = 0.0
                return False
            self._good_pointer, self._good_until = token, time.monotonic() + 1.0
            self._reason = None
            return True
        except (OSError, ValueError, KeyError, RouteError) as error:
            self._good_until = 0.0
            self._reason = error.code if isinstance(error, RouteError) else "qualification_changed"
            return False

    async def refresh(self) -> None:
        async with self._lock:
            current = self.store.current()
            if current is None:
                if not await self.legacy.check():
                    self._reason = str(self.legacy.view().get("reason"))
                    return
                from .b_state import code_location

                assert self.legacy.path is not None
                old = document(self.legacy.path)
                root, _ = code_location()
                config = self.layout.child("config.json")
                value = legacy_generation(
                    old,
                    self.initial,
                    rules_from_binaries(old["binaries"]),
                    code_root=root,
                    config_hash=file_digest(config),
                    origin="migration",
                )
                await self._global(Generation("", Path(), canonical_bytes(value)), full=True)
                current = self.store.publish(value, self.store.token(), source="migration")
            if self.active is None or current.identifier != self.active.identifier:
                self.active, self.snapshot = current, {}
            try:
                await self._global(current)
            except RouteError as error:
                self._reason = error.code
                self._checked_at = time.time()
                self._persist_view()
                return
            self._reason = None
            if self.inspector is None or self.inspector.rules != current.value()["rules"]:
                self.inspector = self.inspector_factory(current.value()["rules"])
            token = self.store.token()
            snapshot = await asyncio.to_thread(
                self.inspector.collect, tuple(self.contexts.values())
            )
            if self.relay is not None:
                await asyncio.to_thread(self.relay.qualify, snapshot)
            # Recheck after the slow signature work; a simultaneous code/config edit wins.
            await self._global(current, full=True)
            if self.store.token() != token:
                self._changed.set()
                return
            value = project_generation(current.value(), snapshot)
            generation = self.store.publish(value, token, source="auto")
            previous = current.identifier
            self.active, self.snapshot, self._reason = generation, snapshot, None
            self._checked_at = time.time()
            if generation.identifier != previous:
                self._event(previous, generation.identifier, "client_compatibility_updated")
            # Native runtime rejection circuits survive unchanged generations but clear on
            # a genuinely new checked client configuration (or an explicit manual apply).
            for endpoint, (identity, _) in tuple(self.circuits.items()):
                if identity != self._endpoint_key(endpoint):
                    self.circuits.pop(endpoint, None)
            await self._prune()
            self._persist_view()

    def _event(self, previous: str, current: str, reason: str) -> None:
        self._events.append(
            {"at": time.time(), "previous": previous, "generation": current, "reason": reason}
        )
        self._events = self._events[-100:]
        atomic_write(
            self.layout,
            self.layout.child("b-native-events.json"),
            canonical_bytes({"events": self._events}),
        )

    def _persist_view(self) -> None:
        view = self.view()
        atomic_write(self.layout, self.layout.child("b-upgrade-status.json"), canonical_bytes(view))
        states = cast(dict[str, Any], view.get("endpoints", {}))
        failures = {
            key: value
            for key, value in states.items()
            if "maintenance" in (value.get("identity"), value.get("receive"), value.get("wake"))
        }
        stamp = hashlib.sha256(canonical_bytes(failures)).hexdigest() if failures else None
        if stamp != self._last_notice and failures and self.legacy.notifier:
            self.legacy.notifier("Agent Pigeon 客户端能力需要适配", str(view["summary"]))
        self._last_notice = stamp

    async def _prune(self) -> None:
        now = time.time()
        self.offers = {k: v for k, v in self.offers.items() if v[0] > now}
        referenced = {v[1] for v in self.offers.values()}
        if self._references is not None:
            referenced.update(await self._references())
        await asyncio.to_thread(self.store.prune, referenced)

    def _endpoint_key(self, endpoint: str) -> str:
        value = self.active.value() if self.active else {}
        evidence = value.get("evidence", {}).get(endpoint, {})
        return hashlib.sha256(canonical_bytes([evidence, value.get("code_files")])).hexdigest()

    def record_failure(self, endpoint: str, reason: str | None) -> None:
        if reason in {
            "native_method_version",
            "native_untrusted_input_unavailable",
            "native_schema_changed",
            "native_method_not_allowed",
            "native_module_unverified",
        }:
            self.circuits[endpoint] = (self._endpoint_key(endpoint), str(reason))
            self._persist_view()

    def _endpoint(self, endpoint: str, action: str) -> dict[str, Any]:
        state = self.snapshot.get("endpoints", {}).get(endpoint, {})
        if state.get("identity") != "ready":
            raise RouteError(state.get("reason") or "identity_evidence_waiting")
        if action in ("receive", "wake"):
            if endpoint in self.circuits:
                raise RouteError(self.circuits[endpoint][1])
            if state.get(action) != "ready":
                raise RouteError(state.get("reason") or "native_capability_waiting")
            if action == "wake" and state.get("receive") == "maintenance":
                raise RouteError(state.get("reason") or "native_route_unverified")
        fact = state["desktop"]
        try:
            valid = trust_identity(Path(fact["path"])) == fact["identity"]
        except OSError, RouteError:
            valid = False
        if not valid:
            self._changed.set()
            raise RouteError("client_update_waiting")
        return cast(dict[str, Any], state)

    def source(self, session: RouteSession, context: dict[str, Any]) -> None:
        self.sources[(session.session_id, session.generation)] = context
        key = context_key(context)
        if key not in self.contexts:
            # Native contexts contain public process facts, never tool arguments or secrets.
            if len(self.contexts) >= 512:
                self.contexts.pop(next(iter(self.contexts)))
            self.contexts[key] = context
            self._changed.set()

    async def source_anchor(
        self,
        sender: RouteSession,
        context: dict[str, Any],
    ) -> dict[str, object]:
        """Attach positive source evidence when accepting the task, before it can wait.

        Only the Hub constructs this internal ledger field from the verified HTTP owner.
        No client/model argument can supply it. It survives a separate Hub restart.
        """
        if not context:
            return {}
        if self.extension and sender.endpoint == self.extension.name:
            verify_live(context)
            return {"_ach_source_runtime": context}
        key = context_key(context)
        evidence = self.snapshot.get("sources", {}).get(key, {})
        proof = evidence.get("proof", {})
        if evidence.get("state") != "ready" or not all(
            same_file(proof[role]) for role in ("cli", "desktop")
        ):
            generation = self.active or self.store.current()
            if generation is not None:
                rules = generation.value()["rules"]
            elif self.legacy.path:
                rules = rules_from_binaries(document(self.legacy.path)["binaries"])
            else:
                raise RouteError("source_identity_waiting")
            # A newly opened process might not have been seen by the background scan.
            # Check its own images before admission, outside the worker's permit window.
            inspector = self.inspector_factory(rules)
            try:
                proof = await asyncio.to_thread(inspector.inspect_new_source, context)
            except RouteError:
                raise
            except Exception as error:
                raise RouteError("source_identity_waiting") from error
            self._changed.set()
        if context.get("endpoint") != sender.endpoint or not all(
            trusted_publisher(proof[role], sender.endpoint)
            and proof[role]["identity"] == context[role]["identity"]
            for role in ("cli", "desktop")
        ):
            raise RouteError("native_publisher_unverified")
        self.snapshot.setdefault("sources", {})[key] = {"state": "ready", "proof": proof}
        return {
            "_ach_source_runtime": context,
            "_ach_source_admission": {
                "session_id": sender.session_id,
                "session_generation": sender.generation,
                "context_key": key,
                "proof": proof,
            },
        }

    @staticmethod
    def _admitted(sender: RouteSession, context: dict[str, Any], record: dict[str, Any]) -> bool:
        proof = record.get("proof", {})
        return bool(
            record.get("session_id") == sender.session_id
            and record.get("session_generation") == sender.generation
            and context.get("endpoint") == sender.endpoint
            and record.get("context_key") == context_key(context)
            and all(
                trusted_publisher(proof.get(role, {}), sender.endpoint)
                and proof[role].get("identity") == context.get(role, {}).get("identity")
                for role in ("cli", "desktop")
            )
        )

    def _verify_sender(
        self,
        sender: RouteSession,
        source_runtime: dict[str, object] | None,
        source_admission: dict[str, object] | None,
        legacy_admitted: bool,
    ) -> None:
        self._endpoint(sender.endpoint, "source")
        actual = self.snapshot.get("sessions", {}).get(sender.session_id, {})
        if actual.get("identity") == "maintenance":
            raise RouteError(actual.get("reason") or "native_publisher_unverified")
        if source_admission is not None:
            if not self._admitted(sender, source_runtime or {}, source_admission):
                raise RouteError("native_process_identity_unverified")
            return
        if legacy_admitted and not source_runtime:
            # Rows preceding admission evidence already have a Hub-authenticated native sender.
            return
        context = source_runtime or self.sources.get((sender.session_id, sender.generation))
        if not context:
            # Pre-migration tasks already carry the verified immutable sender identity.
            # Recheck that endpoint's current signed runtime without rewriting the receipt.
            if sender.endpoint == "claude":
                entry = self.snapshot.get("sessions", {}).get(sender.session_id, {})
                if entry.get("native_id") == sender.native_id and entry.get("identity") == "ready":
                    context = entry.get("context")
            else:
                choices = self.snapshot.get("runtime_contexts", {}).get("codex", [])
                context = choices[0] if choices else None
            if not context:
                raise RouteError("source_identity_waiting")
        self.source(sender, context)
        evidence = self.snapshot.get("sources", {}).get(context_key(context), {})
        if evidence.get("state") != "ready":
            raise RouteError(evidence.get("reason") or "source_identity_waiting")
        for role in ("cli", "desktop"):
            fact = evidence["proof"][role]
            if not same_file(fact):
                raise RouteError("source_identity_waiting")

    async def allow(
        self,
        sender: RouteSession | None,
        receiver: RouteSession,
        action: str,
        *,
        source_runtime: dict[str, object] | None = None,
        source_admission: dict[str, object] | None = None,
        legacy_admitted: bool = False,
    ) -> bool:
        if not await self.check():
            raise RouteError(self._reason or "compatibility_unavailable")
        if not self.enabled:
            return True
        if self.extension and sender and sender.endpoint == self.extension.name:
            if not source_runtime or not self.extension.provider.accepts_id(sender.native_id):
                raise RouteError("source_identity_unverified")
            verify_live(source_runtime)
        elif sender is not None:
            self._verify_sender(sender, source_runtime, source_admission, legacy_admitted)
        if self.extension and receiver.endpoint == self.extension.name:
            if not self.extension.provider.accepts_id(receiver.native_id):
                raise RouteError("receiver_identity_unverified")
            if action == "wake":
                raise RouteError("wake_unavailable")
            if action == "receive":
                self.extension.receiver_proof()
            return True
        self._check_target(receiver, action)
        return True

    def _check_target(self, receiver: RouteSession, action: str) -> None:
        self._endpoint(receiver.endpoint, action)
        if receiver.endpoint == "claude" and action == "receive":
            item = self.snapshot.get("sessions", {}).get(receiver.session_id, {})
            if (
                item.get("identity") != "ready"
                or item.get("receive") != "ready"
                or item.get("native_id") != receiver.native_id
            ):
                raise RouteError(item.get("reason") or "receiver_identity_waiting")
            self._proof_live(item["proof"])

    @staticmethod
    def _proof_live(proof: dict[str, Any]) -> None:
        from .windows_process import process_info

        for role in ("cli", "desktop"):
            fact = proof[role]
            if not same_file(fact):
                raise RouteError("client_update_waiting")
            try:
                process = process_info(fact["pid"])
            except HubError:
                raise RouteError("identity_evidence_waiting") from None
            if process.started_at != fact["started_at"]:
                raise RouteError("native_process_identity_unverified")

    def directory_capability(self, session: RouteSession) -> NativeRoute:
        """Show the latest observed capability. This view grants no wake, claim or write."""
        if self.extension and session.endpoint == self.extension.name:
            if self._reason:
                return NativeRoute(
                    MESSAGE_ENDPOINTS[session.endpoint].route_id, reason=self._reason
                )
            return self.extension.capability(session)
        profile = MESSAGE_ENDPOINTS[session.endpoint]
        route = profile.route_id
        if profile.transport == "sidecar":
            return NativeRoute(route, reason="endpoint_capability_missing")
        state = self.snapshot.get("endpoints", {}).get(session.endpoint, {})
        if session.endpoint == "codex" and self.relay is not None:
            route = ROUTE
            if session.actor_id == self.relay.executor:
                return NativeRoute(route, reason="relay_self_target")
        reason = self._reason or state.get("reason") or "identity_evidence_waiting"
        if self._reason or state.get("identity") != "ready":
            return NativeRoute(route, reason=reason)
        if session.endpoint in self.circuits:
            return NativeRoute(route, reason=self.circuits[session.endpoint][1])
        wake = state.get("wake") == "ready" and state.get("receive") != "maintenance"
        receive = state.get("receive") == "ready"
        if receive and session.endpoint == "claude":
            entry = self.snapshot.get("sessions", {}).get(session.session_id, {})
            receive = (
                entry.get("native_id") == session.native_id
                and entry.get("identity") == "ready"
                and entry.get("receive") == "ready"
            )
            reason = entry.get("reason") or "receiver_identity_waiting"
        return NativeRoute(
            route,
            "verified" if receive else "candidate",
            None if receive else reason,
            receive,
            receive,
            wake,
        )

    async def capability(self, session: RouteSession) -> NativeRoute:
        if self.extension and session.endpoint == self.extension.name:
            if not self.enabled or not await self.check():
                return NativeRoute(
                    MESSAGE_ENDPOINTS[session.endpoint].route_id,
                    reason="compatibility_unavailable",
                )
            return self.directory_capability(session)
        profile = MESSAGE_ENDPOINTS[session.endpoint]
        route = profile.route_id
        if profile.transport == "sidecar":
            return NativeRoute(route, reason="endpoint_capability_missing")
        if session.endpoint == "codex" and self.relay is not None:
            route = ROUTE
            if session.actor_id == self.relay.executor:
                return NativeRoute(route, reason="relay_self_target")
        if not await self.check():
            return NativeRoute(route, reason=self._reason or "compatibility_unavailable")
        wake = False
        try:
            self._check_target(session, "wake")
            wake = True
        except RouteError, OSError:
            pass
        try:
            self._check_target(session, "receive")
            return NativeRoute(route, "verified", None, True, True, wake)
        except (RouteError, OSError) as error:
            reason = error.code if isinstance(error, RouteError) else "identity_evidence_waiting"
            # Wake may be qualified before any session process exists.
            return NativeRoute(route, "candidate", reason, False, False, wake)

    def offer(self, lease: ReceiverLeaseV2) -> RouteProfiles:
        profile = self.profile(lease.session)
        if self.active:
            key = (
                lease.session.session_id,
                lease.boot_id,
                lease.lease_hash,
                lease.process_generation,
            )
            if key not in self.offers:
                self._changed.set()
            self.offers[key] = (lease.expires_at, self.active.identifier, profile)
        return profile

    def offered_profile(self, lease: ReceiverLeaseV2) -> RouteProfiles | None:
        if not self.active:
            return self.initial
        key = (lease.session.session_id, lease.boot_id, lease.lease_hash, lease.process_generation)
        entry = self.offers.get(key)
        return (
            entry[2]
            if (
                entry
                and entry[0] > time.time()
                and entry[1] == self.active.identifier
                and entry[2] == self.profile(lease.session)
            )
            else None
        )

    def bind(
        self,
        session: RouteSession,
        anchor: dict[str, object],
        *,
        profile: RouteProfiles,
        item: RouteTask | ReplyNotice | None,
        permit_id: str,
        at: float,
        action: str,
        target: dict[str, Any] | None = None,
    ) -> dict[str, object]:
        if self.active is None:
            return anchor
        if profile.compatibility_sha256 != self.active.identifier:
            raise RouteError("receiver_profile_stale")
        if self.extension and session.endpoint == self.extension.name:
            if action != "send" or not isinstance(item, RouteTask):
                raise RouteError("native_method_not_allowed")
            proof = self.extension.receiver_proof()
        else:
            state = self._endpoint(session.endpoint, "wake" if action == "wake" else "receive")
            proof = target or {"desktop": state["desktop"]}
        if session.endpoint == "claude" and action != "wake":
            entry = self.snapshot.get("sessions", {}).get(session.session_id, {})
            if entry.get("native_id") != session.native_id or entry.get("receive") != "ready":
                raise RouteError("receiver_identity_waiting")
            proof = entry["proof"]
            self._proof_live(proof)
            if isinstance(item, RouteTask) and item.tracks_interruption and action == "send":
                cli_version = proof["cli"].get("version")
                if same_version(cli_version, entry.get("registry_version")):
                    anchor = {**anchor, PERMIT_CLAUDE_CLI: cli_version}
        ticket = {
            "generation": self.active.identifier,
            "session_id": session.session_id,
            "native_id": session.native_id,
            "action": action,
            "permit_id": permit_id,
            "permit_at": at,
            "target": proof,
            "profile_sha256": hashlib.sha256(canonical_bytes(asdict(profile))).hexdigest(),
            "item_id": (item.request_id if isinstance(item, RouteTask) else item.notification_id)
            if item
            else None,
            "body_sha256": item.envelope.body_sha256 if item else None,
            "mode": item.mode if isinstance(item, RouteTask) else "queue",
        }
        return {**anchor, ANCHOR_KEY: signed_ticket(self.secret, ticket)}

    def view(self) -> dict[str, object]:
        if self.active is None:
            return self.legacy.view()
        endpoints: dict[str, Any] = {}
        if self.extension:
            endpoints[self.extension.name] = self.extension.status()
        for endpoint in ("codex", "claude"):
            state = self.snapshot.get("endpoints", {}).get(endpoint, {})
            endpoints[endpoint] = {
                k: state.get(k, "waiting") for k in ("identity", "receive", "wake", "reason")
            }
            if endpoint in self.circuits:
                endpoints[endpoint].update(receive="maintenance", reason=self.circuits[endpoint][1])
        failures = [
            endpoint + ": " + str(value.get("reason"))
            for endpoint, value in endpoints.items()
            if "maintenance" in (value.get("identity"), value.get("receive"), value.get("wake"))
        ]
        summary = (
            "Agent Pigeon 代码或配置需核对：" + self._reason
            if self._reason
            else (
                "部分客户端能力需要适配：" + "; ".join(failures)
                if failures
                else "客户端兼容性由 Agent Pigeon 自动维护。"
            )
        )
        return {
            "state": "paused" if self._reason else "ready",
            "sending_paused": self._reason is not None,
            "reason": self._reason,
            "event_id": self.active.identifier,
            "observed_at": self._checked_at,
            "summary": summary,
            "recheck_command": source_command(
                "--store", str(self.layout.root), "upgrade", "report", "--json"
            ),
            "generation": self.active.identifier,
            "endpoints": endpoints,
            "latest_event": self._events[-1] if self._events else None,
            "native_circuits": dict(self.circuits),
            "baseline": [],
            "current": [],
        }
