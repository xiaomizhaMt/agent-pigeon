"""Native transport composition. Qualification defaults off; installation grants no bypass."""

import asyncio
import os
import time
from dataclasses import asdict, replace
from pathlib import Path
from typing import cast

from agent_context_hub.adapters.message_rounds import (
    Record,
    claude_input,
    codex_input,
    observe_rounds,
)
from agent_context_hub.domain.endpoints import MESSAGE_ENDPOINTS
from agent_context_hub.domain.errors import HubError
from agent_context_hub.domain.message_routes import (
    NativeRoute,
    ReplyNotice,
    RouteAttempt,
    RouteError,
    RouteObservation,
    RouteSession,
    RouteTask,
)
from agent_context_hub.infrastructure.storage.message_receivers import MessageReceivers
from agent_context_hub.infrastructure.storage.objects import FileObjects

from .antigravity_bridge import AntigravityBridge
from .auto_compatibility import AutoQualificationGuard
from .codex_diagnostics import CodexRejectionDiagnostics
from .codex_host import verify_profile
from .desktop_relay import PIN, ROUTE, DesktopRelay
from .qualification_generations import ANCHOR_KEY
from .qualified_worker import verify_ticket
from .route_child import run_route_child
from .route_profiles import RouteProfiles
from .route_sources import (
    anchor,
    confirmed_codex_records,
    evidence_window,
    observation_records,
    records,
    source_path,
)
from .windows_process import file_version

SourceKey = tuple[str, str, str, int | None]


class NativeSessionTransport:
    def __init__(
        self,
        receivers: MessageReceivers,
        profiles: RouteProfiles,
        objects: FileObjects | None = None,
        *,
        qualification: AutoQualificationGuard | None = None,
        relay: DesktopRelay | None = None,
        extension: AntigravityBridge | None = None,
    ) -> None:
        self.receivers, self._profiles = receivers, profiles
        self.qualification = qualification
        self.relay = relay
        self.extension = extension
        self._owners: dict[str, dict[str, object]] = {}
        self.objects = objects
        self._statuses: dict[str, tuple[str, float]] = {}
        self._profile_signature: tuple[int, int, int] | None = None
        self._rejections: CodexRejectionDiagnostics | None = None
        self._codex_rechecks: dict[str, float] = {}

    @property
    def profiles(self) -> RouteProfiles:
        return self.qualification.profile() if self.qualification else self._profiles

    def profile_for(self, session: RouteSession) -> RouteProfiles:
        return self.qualification.profile(session) if self.qualification else self._profiles

    async def bind_permit(
        self,
        item: RouteTask | ReplyNotice,
        permit_id: str,
        at: float,
        anchor: dict[str, object],
        profile: RouteProfiles | None = None,
    ) -> dict[str, object]:
        if not self.qualification or not self.qualification.enabled:
            return anchor
        session = item.receiver if isinstance(item, RouteTask) else item.recipient
        target = None
        if session.endpoint == "codex":
            owner = self._owners.get(session.session_id)
            state = self.qualification.snapshot.get("endpoints", {}).get("codex", {})
            if not owner or owner.get("identity") != state.get("desktop", {}).get("identity"):
                raise RouteError("native_host_unverified")
            target = {"desktop": owner}
        return self.qualification.bind(
            session,
            anchor,
            profile=profile or self.profile_for(session),
            item=item,
            permit_id=permit_id,
            at=at,
            action="send",
            target=target,
        )

    def _pinned(self, item: RouteTask | ReplyNotice) -> RouteProfiles:
        session = item.receiver if isinstance(item, RouteTask) else item.recipient
        ticket = item.anchor.get(ANCHOR_KEY)
        if self.qualification and isinstance(ticket, dict):
            return self.qualification.store.load(str(ticket["generation"])).profile()
        return self.profile_for(session)

    async def _record_rejection(
        self, item_id: str, receiver: RouteSession, result: dict[str, object]
    ) -> None:
        if self.qualification:
            self.qualification.record_failure(receiver.endpoint, str(result.get("reason")))
        if "native_rejection" not in result:
            return
        try:
            if self._rejections is None:
                self._rejections = CodexRejectionDiagnostics(self.receivers.state.layout)
            await asyncio.wait_for(
                asyncio.to_thread(self._rejections.record, item_id, receiver.actor_id, result), 0.25
            )
        except Exception:
            # Logging cannot turn a rejection into success or cause another native attempt.
            pass

    def task_binding(
        self, sender: RouteSession, receiver: RouteSession
    ) -> dict[str, object]:
        if not self.relay or receiver.endpoint != "codex":
            return {}
        if self.relay.provider == "attached" and (
            sender.endpoint != "codex" or sender.actor_id != self.relay.executor
        ):
            raise RouteError("relay_context_missing")
        return {PIN: self.relay.binding, "relay_source_id": self.relay.executor}

    def check_route(self, task: RouteTask) -> None:
        if task.receiver.endpoint != "codex":
            return
        if self.relay is not None:
            self.relay.check_task(task)
        elif PIN in task.anchor or "relay_source_id" in task.anchor:
            raise RouteError("relay_binding_mismatch")

    def is_pull(self, session: RouteSession) -> bool:
        return MESSAGE_ENDPOINTS[session.endpoint].transport == "receiver"

    def _instance(self) -> dict[str, object]:
        return {
            "service_runtime": str(self.receivers.state.layout.child("runtime.json")),
            "service_instance_id": self.receivers.instance_id,
        }

    async def capability(self, session: RouteSession) -> NativeRoute:
        profile = MESSAGE_ENDPOINTS[session.endpoint]
        if profile.transport == "sidecar" and (
            self.extension is None or session.endpoint != self.extension.name
        ):
            return NativeRoute(profile.route_id, reason="endpoint_capability_missing")
        if self.relay is not None and session.endpoint == "codex":
            if not self.qualification or not self.qualification.enabled:
                return NativeRoute(ROUTE, reason="relay_qualification_missing")
            if self.qualification.relay != self.relay:
                return NativeRoute(ROUTE, reason="relay_binding_mismatch")
        if self.qualification and self.qualification.enabled:
            return await self.qualification.capability(session)
        route = profile.route_id
        if profile.transport == "sidecar":
            return NativeRoute(route, reason="compatibility_unavailable")
        try:
            if session.endpoint == "codex":
                if not self.profiles.codex_qualified or not self.profiles.codex_desktop_path:
                    raise RouteError("native_route_unverified")
                exe = Path(self.profiles.codex_desktop_path)
                a, b = exe.stat(), (exe.parent / "resources/app.asar").stat()
                signature = a.st_mtime_ns, b.st_mtime_ns, b.st_size
                if self._profile_signature != signature:
                    await asyncio.to_thread(verify_profile, self.profiles)
                    self._profile_signature = signature
            else:
                if (
                    not self.profiles.claude_qualified
                    or not self.profiles.claude_versions
                    or not self.profiles.claude_cli_path
                    or not self.profiles.claude_desktop_path
                ):
                    raise RouteError("native_route_unverified")
                desktop = await asyncio.to_thread(file_version, self.profiles.claude_desktop_path)
                cli = await asyncio.to_thread(file_version, self.profiles.claude_cli_path)
                if not any((a, b) == (cli, desktop) for _, a, b in self.profiles.claude_versions):
                    raise RouteError("native_route_unverified")
                current = await self.receivers.get(session.session_id, time.time())
                if current and current.versions not in self.profiles.claude_versions:
                    raise RouteError("native_route_unverified")
            return NativeRoute(route, "verified", None, True, True, True)
        except Exception:
            return NativeRoute(route)

    async def status(self, session: RouteSession) -> str:
        if self.extension and session.endpoint == self.extension.name:
            current = await self.extension.identify(session.actor_id)
            return current.runtime_status
        if MESSAGE_ENDPOINTS[session.endpoint].transport == "sidecar":
            return "not_running"
        if self.is_pull(session):
            lease = await self.receivers.get(session.session_id, time.time())
            return lease.runtime_status if lease else "not_running"
        if self.relay is not None:
            if (await self.capability(session)).qualification != "verified":
                raise RouteError("relay_qualification_missing")
            assert self.qualification is not None
            info = self.qualification.snapshot["endpoints"]["codex"]
            if info.get("relay_binding") != self.relay.binding:
                raise RouteError("relay_binding_mismatch")
            status = await asyncio.to_thread(self.relay.status, session)
            self._owners[session.session_id] = info["relay_owner"]
            self._statuses[session.session_id] = (status, time.monotonic())
            return status
        result = await run_route_child(
            {
                **self._instance(),
                "action": "status",
                "session": asdict(session),
                "profile": asdict(self.profiles),
            }
        )
        owner = result.get("native_owner")
        if isinstance(owner, dict):
            self._owners[session.session_id] = owner
        if self.qualification:
            self.qualification.record_failure(session.endpoint, str(result.get("reason")))
        state = result.get("state")
        observed = state if state in ("running_idle", "running_busy", "not_running") else "unknown"
        self._statuses[session.session_id] = (observed, time.monotonic())
        return observed

    async def known_status(self, session: RouteSession) -> str:
        """Directory reads use cached observations, never one native call per listed chat."""
        if self.extension and session.endpoint == self.extension.name:
            return session.runtime_status if self.extension.ready() else "not_running"
        if self.is_pull(session):
            lease = await self.receivers.get(session.session_id, time.time())
            return lease.runtime_status if lease else "unknown"
        value = self._statuses.get(session.session_id)
        return value[0] if value and time.monotonic() - value[1] <= 20 else "unknown"

    def not_ready_reason(self, session: RouteSession) -> str | None:
        if not self.is_pull(session):
            return None
        return self.receivers.diagnostics.reason(session.actor_id)

    async def wake(self, session: RouteSession) -> str:
        if MESSAGE_ENDPOINTS[session.endpoint].transport == "sidecar":
            return "wake_unavailable"
        profile = self.profile_for(session)
        qualification: dict[str, object] = {}
        if self.qualification and self.qualification.enabled:
            await self.qualification.allow(None, session, "wake")
            qualification = self.qualification.bind(
                session,
                {},
                profile=profile,
                item=None,
                permit_id="wake",
                at=time.time(),
                action="wake",
            )
        result = await run_route_child(
            {
                **self._instance(),
                "action": "wake",
                "session": asdict(session),
                "profile": asdict(profile),
                "qualification": qualification,
            }
        )
        return "waking" if result.get("state") == "waking" else "wake_failed"

    async def capture(self, session: RouteSession) -> dict[str, object]:
        if MESSAGE_ENDPOINTS[session.endpoint].transport == "sidecar":
            if self.extension is None or session.endpoint != self.extension.name:
                raise RouteError("endpoint_capability_missing")
            return await self.extension.capture(session)
        return await asyncio.to_thread(anchor, session)

    async def send(self, task: RouteTask) -> RouteAttempt:
        if self.extension and task.receiver.endpoint == self.extension.name:
            if not self.qualification or not self.qualification.enabled:
                return RouteAttempt("not_sent", "qualification_changed")
            ticket = await asyncio.to_thread(
                verify_ticket, {**self._instance(), "action": "send"},
                self._pinned(task), task.receiver, task,
            )
            if not ticket:
                return RouteAttempt("not_sent", "qualification_changed")
            return await self.extension.send(task, ticket["target"])
        if task.receiver.endpoint != "codex":
            return RouteAttempt("not_sent", "receiver_owned_transport_required")
        try:
            self.check_route(task)
            if self.relay is not None:
                if not self.qualification or not self.qualification.enabled:
                    raise RouteError("relay_qualification_missing")
                profile = self._pinned(task)
                ticket = await asyncio.to_thread(
                    verify_ticket, {**self._instance(), "action": "send"},
                    profile, task.receiver, task,
                )
                if ticket is None or not self.qualification.active or (
                    self.qualification.active.identifier != ticket["generation"]
                    or self.qualification.active.value()["evidence"]["codex"].get("relay_binding")
                    != self.relay.binding
                ):
                    raise RouteError("relay_binding_mismatch")
                return await self.relay.deliver(task)
        except RouteError as exc:
            return RouteAttempt("not_sent", exc.code)
        result = await run_route_child(
            {
                **self._instance(),
                "action": "send",
                "session": asdict(task.receiver),
                "profile": asdict(self._pinned(task)),
                "item": asdict(task),
                "notification": False,
            }
        )
        await self._record_rejection(task.request_id, task.receiver, result)
        state, reason = result.get("state"), result.get("reason")
        if state not in ("not_sent", "write_unconfirmed", "unknown"):
            return RouteAttempt("unknown", "native_result_unrecognized")
        return RouteAttempt(state, reason if isinstance(reason, str) else None)

    async def notify(self, notice: ReplyNotice) -> RouteAttempt:
        if self.relay and notice.recipient.endpoint == "codex":
            return RouteAttempt("not_sent", "relay_read_reply_only")
        if notice.recipient.endpoint != "codex":
            return RouteAttempt("not_sent", "receiver_owned_transport_required")
        result = await run_route_child(
            {
                **self._instance(),
                "action": "send",
                "session": asdict(notice.recipient),
                "profile": asdict(self._pinned(notice)),
                "item": asdict(notice),
                "notification": True,
            }
        )
        await self._record_rejection(notice.notification_id, notice.recipient, result)
        state, reason = result.get("state"), result.get("reason")
        if state not in ("not_sent", "write_unconfirmed", "unknown"):
            return RouteAttempt("unknown", "native_result_unrecognized")
        return RouteAttempt(state, reason if isinstance(reason, str) else None)

    async def _observation_window(
        self, receiver: RouteSession, data: tuple[Record, ...]
    ) -> dict[str, object]:
        if self.objects is None:
            raise RouteError("native_evidence_unavailable")
        raw = await asyncio.to_thread(evidence_window, receiver, data)
        stored = await self.objects.put(raw)
        return {
            "window_object": asdict(stored),
            "start": data[0][1]["start"],
            "end": data[-1][1]["end"],
            "session_id": receiver.session_id,
            "native_generation": receiver.generation,
        }

    async def _read_source(
        self, group: list[RouteTask]
    ) -> tuple[tuple[Record, ...], list[RouteTask], list[RouteObservation]]:
        first = group[0]
        end: int | None = None
        if all(task.anchor == first.anchor for task in group):
            try:
                return await asyncio.to_thread(records, first.receiver, first.anchor), group, []
            except RouteError as error:
                data: tuple[Record, ...] = ()
                errors = {t.request_id: error.code for t in group}
        else:
            data, errors, end = await asyncio.to_thread(
                observation_records, first.receiver, {t.request_id: t.anchor for t in group}
            )
        readable = [t for t in group if t.request_id not in errors]
        candidates = [
            t for t in group if first.receiver.endpoint == "codex"
            and errors.get(t.request_id) == "observation_limit" and t.has_window(t.source_evidence)
            and (
                t.state in ("delivered", "awaiting_reply")
                or (t.state, t.reason) == ("unknown", "observation_limit")
            )
        ]
        if candidates:
            # Old receipts share one longer replay slot per source per poll. A newer
            # independently readable receipt never has to wait for those rechecks.
            chosen = min(candidates, key=lambda t: self._codex_rechecks.get(t.request_id, 0.0))
            for t in candidates:
                del errors[t.request_id]
            if time.monotonic() >= self._codex_rechecks.get(chosen.request_id, 0.0):
                if end is None:
                    end = await asyncio.to_thread(
                        lambda: source_path(first.receiver).stat().st_size
                    )
                merged = {cast(int, proof["start"]): (row, proof) for row, proof in data}
                try:
                    found = await asyncio.to_thread(confirmed_codex_records, chosen, end)
                    if any(
                        p["start"] in merged and merged[p["start"]][1] != p for _, p in found
                    ):
                        raise RouteError("source_generation_changed")
                except (OSError, ValueError, RouteError) as error:
                    errors[chosen.request_id] = (
                        error.code if isinstance(error, RouteError)
                        else "native_evidence_unavailable"
                    )
                else:
                    merged.update((cast(int, p["start"]), (row, p)) for row, p in found)
                    readable.append(chosen)
                    data = tuple(merged[k] for k in sorted(merged))
                self._codex_rechecks[chosen.request_id] = time.monotonic() + 30
        return data, readable, [
            self._unread(t, errors[t.request_id]) for t in group if t.request_id in errors
        ]

    async def observe(self, tasks: tuple[RouteTask, ...]) -> tuple[RouteObservation, ...]:
        imported: list[RouteObservation] = []
        if self.extension:
            for task in tasks:
                if task.receiver.endpoint == self.extension.name:
                    imported.append(await self.extension.observe(task))
        tasks = tuple(
            t for t in tasks if MESSAGE_ENDPOINTS[t.receiver.endpoint].transport != "sidecar"
        )
        by_source: dict[SourceKey, list[RouteTask]] = {}
        for task in tasks:
            # A conversation can rotate logs without changing its ID. Byte offsets and
            # anchors from different physical sources must never be compared or shared.
            receiver, inode = task.receiver, task.anchor.get("inode")
            key = (
                receiver.session_id,
                receiver.generation,
                os.path.normcase(receiver.source_path),
                inode if type(inode) is int else None,
            )
            by_source.setdefault(key, []).append(task)
        active = {t.request_id for t in tasks}
        self._codex_rechecks = {k: v for k, v in self._codex_rechecks.items() if k in active}
        results = []
        for group in by_source.values():
            try:
                if (
                    not self.qualification
                    and (await self.capability(group[0].receiver)).qualification != "verified"
                ):
                    raise RouteError("native_route_unverified")
                data, group, failed = await self._read_source(group)
                results.extend(failed)
                if not group:
                    continue
                observed = observe_rounds(tuple(group), data, time.time())
                originals = {t.request_id: t for t in group}
                first_inputs_or_replies = {
                    item.request_id
                    for item in observed
                    if item.final is not None
                    or (
                        item.native_input is not None
                        and originals[item.request_id].native_input is None
                    )
                }
                closing = any(item.closes_interrupted_round for item in observed)
                window: dict[str, object] | None = None
                window_error: str | None = None
                if first_inputs_or_replies or closing:
                    try:
                        window = await self._observation_window(group[0].receiver, data)
                    except (HubError, OSError, ValueError, RouteError) as error:
                        if not closing:
                            raise
                        window_error = (
                            error.code
                            if isinstance(error, RouteError)
                            else "native_evidence_unavailable"
                        )
                for item in observed:
                    original = originals[item.request_id]
                    if window_error is not None:
                        if item.closes_interrupted_round:
                            # Preserve delivery proof until the closing window can be stored.
                            results.append(
                                RouteObservation(
                                    original.request_id, original.state, original.reason,
                                    original.native_round, original.native_input,
                                    original.actual_mode,
                                )
                            )
                            continue
                        if item.request_id in first_inputs_or_replies:
                            results.append(
                                RouteObservation(item.request_id, "unknown", window_error)
                            )
                            continue
                    if (
                        item.state == "delivering"
                        and original.permit_at is not None
                        and time.time() > original.permit_at + 5
                    ):
                        item = replace(item, state="unknown", reason="receiver_result_missing")
                    if (
                        window is not None and item.native_input is not None
                        and (first_inputs_or_replies or item.closes_interrupted_round)
                    ):
                        item = replace(item, evidence=(window,))
                        if item.final is not None:
                            item = replace(
                                item,
                                final=replace(
                                    item.final,
                                    source_evidence=item.final.source_evidence + (window,),
                                ),
                            )
                    results.append(item)
            except (OSError, ValueError, RouteError) as error:
                reason = (
                    error.code if isinstance(error, RouteError) else "native_evidence_unavailable"
                )
                results.extend(self._unread(t, reason) for t in group)
        return tuple([*results, *imported])

    @staticmethod
    def _unread(task: RouteTask, reason: str) -> RouteObservation:
        if reason == "observation_limit" and task.state == "unknown" and task.reason:
            # An incomplete reread cannot supersede an actual conflict or rejection.
            reason = task.reason
        return RouteObservation(
            task.request_id, "unknown", reason, task.native_round, task.native_input,
            task.actual_mode,
        )

    async def notice_delivered(self, notice: ReplyNotice) -> bool:
        # Delivery is the native input, not a model acknowledgement that might loop.
        if (
            not self.qualification
            and (await self.capability(notice.recipient)).qualification != "verified"
        ):
            return False
        if notice.delivery_channel == "claude_hook" and notice.exit_reported_at is None:
            return False
        data = await asyncio.to_thread(records, notice.recipient, notice.anchor)
        if notice.delivery_channel == "claude_hook":
            from agent_context_hub.adapters.claude_wake import delivered

            return delivered(notice, data)
        placeholder = RouteTask(
            notice.notification_id,
            notice.notification_id,
            "",
            notice.recipient,
            notice.recipient,
            "",
            None,
            (),
            "queue",
            notice.envelope,
            0,
            anchor=notice.anchor,
        )
        match = (claude_input if notice.recipient.endpoint == "claude" else codex_input)(
            placeholder, data
        )
        return match is not None
