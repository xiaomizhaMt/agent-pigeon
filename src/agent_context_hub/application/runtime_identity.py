"""Fresh bind/prepare/ack observations with bounded batch reuse; no identity migration."""

from dataclasses import replace

from agent_context_hub.domain.archive import RecordInfo, SnapshotManifest
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.runtime_identity import PURPOSES, RuntimeAuthorization, RuntimeProbe
from agent_context_hub.domain.sync import BoundSource, Delivery, Pair

from .archives import ArchiveService
from .native_identity import NativeIdentityService
from .runtime_ports import ProbeCatalog, ProbeCodec
from .service import HubService
from .sync_ports import SyncCatalog


def claude_member(pair: Pair) -> BoundSource:
    members = [m for m in (pair.left, pair.right) if m.identity.endpoint == "claude"]
    if len(members) != 1:
        raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
    return members[0]


class RuntimeIdentityService:
    def __init__(
        self,
        hub: HubService,
        archives: ArchiveService,
        pairs: SyncCatalog,
        catalog: ProbeCatalog,
        codec: ProbeCodec,
        instance_id: str,
        native: NativeIdentityService | None = None,
    ) -> None:
        self.hub, self.archives, self.pairs = hub, archives, pairs
        self.catalog, self.codec, self.instance_id = catalog, codec, instance_id
        self.native = native

    async def request(self, pair: Pair, purpose: str) -> RuntimeProbe:
        if purpose not in PURPOSES or pair.state != ("proposed" if purpose == "bind" else "active"):
            raise HubError(ErrorCode.INVALID_INPUT)
        if pair.issue == ErrorCode.RUNTIME_IDENTITY_CHANGED.value:
            raise HubError(ErrorCode.RUNTIME_IDENTITY_CHANGED)
        member = claude_member(pair)
        previous = await self.archives.manifest(member.snapshot)
        identifier = self.hub.ids.new()
        command, prompt, reply, output = self.codec.instruction(identifier)
        now = self.hub.clock.now()
        probe = RuntimeProbe(
            identifier,
            pair.pair_id,
            purpose,
            self.instance_id,
            member.source_key,
            member.generation,
            member.identity,
            member.snapshot,
            previous.evidence.complete_end,
            now,
            now + 300,
            command,
            prompt,
            reply,
            output,
        )
        await self.catalog.save(probe, None)
        return probe

    def _fresh(self, probe: RuntimeProbe) -> None:
        if (
            probe.instance_id != self.instance_id
            or not probe.created_at <= self.hub.clock.now() < probe.expires_at
        ):
            raise HubError(ErrorCode.RUNTIME_IDENTITY_REQUIRED)

    async def report(
        self, probe_id: str, desktop_id: str | None, log_id: str | None
    ) -> RuntimeProbe:
        probe = await self.catalog.get(probe_id)
        self._fresh(probe)
        latest = await self.catalog.latest(probe.pair_id, probe.purpose)
        if latest != probe or probe.state != "issued":
            raise HubError(ErrorCode.RUNTIME_IDENTITY_REQUIRED)
        updated = replace(
            probe,
            state="reported",
            revision=probe.revision + 1,
            desktop_id=desktop_id,
            log_id=log_id,
        )
        await self.catalog.save(updated, probe.revision)
        return updated

    async def controls(
        self, manifest: SnapshotManifest, records: tuple[tuple[RecordInfo, bytes], ...]
    ) -> frozenset[str]:
        if manifest.source.source_format != "claude":
            return frozenset()
        probes = await self.catalog.for_source(manifest.source_key)
        evidence = self.codec.evidence(manifest, records, probes)
        return frozenset(key for item in evidence for key in item.origins)

    async def authorize(self, pair: Pair, purpose: str) -> RuntimeAuthorization:
        if pair.issue == ErrorCode.RUNTIME_IDENTITY_CHANGED.value:
            raise HubError(ErrorCode.RUNTIME_IDENTITY_CHANGED)
        probe = await self.catalog.latest(pair.pair_id, purpose)
        if probe is None or probe.state != "reported":
            raise HubError(ErrorCode.RUNTIME_IDENTITY_REQUIRED)
        self._fresh(probe)
        if probe.desktop_id is None or probe.log_id is None:
            raise HubError(ErrorCode.RUNTIME_IDENTITY_REQUIRED)
        member = claude_member(pair)
        if (
            probe.target != member.identity
            or probe.source_key != member.source_key
            or probe.source_generation != member.generation
        ):
            raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED)
        if purpose != "bind" and pair.claude_desktop_id is None:
            raise HubError(ErrorCode.RUNTIME_IDENTITY_REQUIRED)
        if pair.claude_desktop_id is None and probe.log_id != member.identity.session_id:
            # A report from the wrong initial candidate cannot poison a pending pair.
            raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED)
        if (
            probe.desktop_id == pair.claude_desktop_id
            and probe.log_id != member.identity.session_id
        ):
            # The known desktop reports a new incarnation. Pause; do not follow the new file.
            await self._pause_changed(pair)
        # A fresh claim alone is insufficient: locate the exact collector call/result.
        original = await self.archives.manifest(member.snapshot)
        snapshot = await self.archives.archive_selected(original.source.source_locator)
        manifest, _, records = await self.archives.evidence(snapshot.snapshot_id)
        if (
            manifest.source.identity != member.identity
            or manifest.source_generation != member.generation
        ):
            await self._pause_changed(pair)
        if not self.codec.evidence(manifest, records, (probe,)):
            raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED)
        if pair.claude_desktop_id is not None and (
            probe.desktop_id != pair.claude_desktop_id or probe.log_id != member.identity.session_id
        ):
            # Only evidence in the bound source can turn a different desktop claim into a conflict.
            await self._pause_changed(pair)
        self._fresh(probe)
        await self.catalog.save(
            replace(probe, state="used", revision=probe.revision + 1), probe.revision
        )
        return RuntimeAuthorization(probe.probe_id, probe.desktop_id)

    async def authorize_batch(self, pair: Pair, delivery: Delivery) -> None:
        """Capacity/pointer/read controls reuse only this batch's current prepare observation."""
        if pair.issue == ErrorCode.RUNTIME_IDENTITY_CHANGED.value:
            raise HubError(ErrorCode.RUNTIME_IDENTITY_CHANGED)
        if delivery.identity_probe_id and delivery.identity_probe_id.startswith("hook:"):
            if self.native is None:
                raise HubError(ErrorCode.RUNTIME_IDENTITY_REQUIRED)
            await self.native.authorize_batch(pair, delivery)
            return
        if delivery.identity_probe_id is None or pair.claude_desktop_id is None:
            raise HubError(ErrorCode.RUNTIME_IDENTITY_REQUIRED)
        probe = await self.catalog.get(delivery.identity_probe_id)
        self._fresh(probe)
        member = claude_member(pair)
        if (
            delivery.pair_id != pair.pair_id
            or probe.pair_id != pair.pair_id
            or probe.purpose != "prepare"
            or probe.state != "used"
            or probe.source_key != member.source_key
            or probe.source_generation != member.generation
            or probe.target != member.identity
            or probe.log_id != member.identity.session_id
            or probe.desktop_id != pair.claude_desktop_id
        ):
            raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED)

    async def _pause_changed(self, pair: Pair) -> None:
        await self.pairs.save(
            replace(
                pair, issue=ErrorCode.RUNTIME_IDENTITY_CHANGED.value, revision=pair.revision + 1
            ),
            pair.revision,
        )
        raise HubError(ErrorCode.RUNTIME_IDENTITY_CHANGED)
