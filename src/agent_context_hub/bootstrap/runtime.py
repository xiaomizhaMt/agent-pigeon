import asyncio
import contextlib
import json
import secrets
import socket
import sys
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from pathlib import Path

from agent_context_hub.adapters.control_tickets import digest
from agent_context_hub.adapters.controls import NativeControls
from agent_context_hub.adapters.inheritance import NativeInheritance
from agent_context_hub.adapters.message_tasks import MessageTaskCodec
from agent_context_hub.adapters.receipts import NativeReceipts
from agent_context_hub.adapters.route_envelope import MessageRouteCodec
from agent_context_hub.adapters.runtime_identity import ClaudeProbeCodec
from agent_context_hub.adapters.search import NativeTextFields
from agent_context_hub.adapters.sync_context import ContextCodec
from agent_context_hub.application.archives import ArchiveService
from agent_context_hub.application.browsing import BrowseService
from agent_context_hub.application.controls import ControlService
from agent_context_hub.application.inventory import ExplicitInventory, InventoryService
from agent_context_hub.application.legacy import LegacyService
from agent_context_hub.application.messaging import MessagingService
from agent_context_hub.application.messaging_peers import MessagingPeers
from agent_context_hub.application.native_flow import NativeFlow
from agent_context_hub.application.native_identity import NativeIdentityService
from agent_context_hub.application.native_ports import CurrentClients
from agent_context_hub.application.project_ports import ClientProjects
from agent_context_hub.application.read_copies import ReadCopyService
from agent_context_hub.application.recovery import RecoveryService
from agent_context_hub.application.runtime_identity import RuntimeIdentityService
from agent_context_hub.application.service import HubService
from agent_context_hub.application.session_messaging import SessionMessaging
from agent_context_hub.application.sync import SyncService
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.messaging import CompletionMethod, ObserverCapabilities
from agent_context_hub.infrastructure.client_inventory import LocalInventory, UnavailableInventory
from agent_context_hub.infrastructure.client_projects import (
    LocalClientProjects,
    metadata_scope,
)
from agent_context_hub.infrastructure.native_clients import LocalCurrentClients
from agent_context_hub.infrastructure.runtime.claude_peer import (
    LocalPeerMetadata,
    WindowsPeerVerifier,
)
from agent_context_hub.infrastructure.runtime.claude_wake_install import available as wake_available
from agent_context_hub.infrastructure.runtime.compatibility import (
    QualificationGuard,
    notice_callback,
)
from agent_context_hub.infrastructure.runtime.config import Settings, legacy_configuration
from agent_context_hub.infrastructure.runtime.drafts import cleanup as cleanup_drafts
from agent_context_hub.infrastructure.runtime.files import atomic_write, finish_io, json_bytes
from agent_context_hub.infrastructure.runtime.human_observer import HumanMessageObserver
from agent_context_hub.infrastructure.runtime.instance import StoreInstance
from agent_context_hub.infrastructure.runtime.lease_secrets import Sha256LeaseDigests
from agent_context_hub.infrastructure.runtime.message_acceptance import (
    AcceptancePolicy,
    load_acceptance,
)
from agent_context_hub.infrastructure.runtime.message_contexts import MessageContexts
from agent_context_hub.infrastructure.runtime.message_evidence import NativeMessageEvidence
from agent_context_hub.infrastructure.runtime.native_versions import file_digest
from agent_context_hub.infrastructure.runtime.paths import StoreLayout
from agent_context_hub.infrastructure.runtime.primitives import (
    FileDiagnostics,
    RandomIds,
    SystemClock,
)
from agent_context_hub.infrastructure.runtime.route_caller import RouteCallerVerifier
from agent_context_hub.infrastructure.runtime.route_directory import InstalledRouteDirectory
from agent_context_hub.infrastructure.runtime.route_profiles import RouteProfiles, load_profiles
from agent_context_hub.infrastructure.runtime.session_transport import NativeSessionTransport
from agent_context_hub.infrastructure.sources import LocalSources
from agent_context_hub.infrastructure.storage.archive_catalog import SqliteArchives
from agent_context_hub.infrastructure.storage.archive_codec import ArchiveCodec
from agent_context_hub.infrastructure.storage.controls import SqliteControls
from agent_context_hub.infrastructure.storage.delivery_files import FileDeliveries
from agent_context_hub.infrastructure.storage.index import FileGateIndex
from agent_context_hub.infrastructure.storage.legacy import SqliteLegacy
from agent_context_hub.infrastructure.storage.message_receivers import MessageReceivers
from agent_context_hub.infrastructure.storage.message_routes import SqliteMessageRoutes
from agent_context_hub.infrastructure.storage.messaging import SqliteMessages
from agent_context_hub.infrastructure.storage.messaging_peers import SqliteMessagingPeers
from agent_context_hub.infrastructure.storage.native_hooks import SqliteHooks
from agent_context_hub.infrastructure.storage.objects import FileObjects
from agent_context_hub.infrastructure.storage.read_copies import SqliteReadCopies
from agent_context_hub.infrastructure.storage.recovery import SqliteRecovery
from agent_context_hub.infrastructure.storage.runtime_probes import SqliteProbes
from agent_context_hub.infrastructure.storage.sqlite import SqliteState
from agent_context_hub.infrastructure.storage.sync_catalog import SqliteSync


@dataclass(frozen=True)
class Runtime:
    service: HubService
    objects: FileObjects
    layout: StoreLayout
    instance_id: str
    token: str
    csrf: str
    port: int
    archives: ArchiveService
    sync: SyncService
    browsing: BrowseService
    inventory: InventoryService
    native_identity: NativeIdentityService | None
    hook_token: str
    native_flow: NativeFlow | None
    controls: ControlService
    recovery: RecoveryService | None
    legacy: LegacyService
    messaging: MessagingPeers | None = None
    peer_verifier: WindowsPeerVerifier | None = None
    message_tasks: MessagingService | None = None
    session_messaging: SessionMessaging | None = None
    route_verifier: RouteCallerVerifier | None = None
    route_receivers: MessageReceivers | None = None
    route_contexts: MessageContexts | None = None
    route_profiles: RouteProfiles = RouteProfiles()


def application_root() -> Path:
    source = Path(__file__).resolve()
    if source.parents[2].name == "src":
        return source.parents[3]
    return Path(sys.prefix).resolve()


def _identity(layout: StoreLayout) -> str:
    path = layout.child("identity.json")
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data["format_version"] != 1 or not isinstance(data["store_id"], str):
                raise ValueError("identity_format")
            return str(uuid.UUID(data["store_id"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise HubError(ErrorCode.STORAGE_CORRUPT) from exc
    if layout.child("state.sqlite").exists():
        raise HubError(ErrorCode.STORAGE_CORRUPT)
    store_id = str(uuid.uuid4())
    atomic_write(layout, path, json_bytes({"format_version": 1, "store_id": store_id}))
    return store_id


@contextlib.asynccontextmanager
async def assembled(
    settings: Settings,
    port: int,
    *,
    projects: ClientProjects | None = None,
    current_clients: CurrentClients | None = None,
) -> AsyncIterator[Runtime]:
    layout = StoreLayout.resolve(settings.store, application_root=application_root())
    await asyncio.to_thread(layout.initialize)
    with StoreInstance(layout):
        store_id = await finish_io(lambda: _identity(layout))
        state = SqliteState(layout, store_id)
        service = HubService(
            state, FileGateIndex(layout), SystemClock(), RandomIds(), FileDiagnostics(layout)
        )
        service.native_scopes = settings.native_scopes
        service.legacy_configuration = legacy_configuration(settings)
        objects = FileObjects(layout)
        local_sources = LocalSources(settings.source_roots, forbidden=layout.root)
        archives = ArchiveService(
            local_sources,
            objects,
            SqliteArchives(state),
            ArchiveCodec(),
            SystemClock(),
            RandomIds(),
            FileDiagnostics(layout),
        )
        instance_id = str(uuid.uuid4())
        entry = (
            ((application_root() / "scripts/run_hub.py").as_posix(),)
            if (application_root() / "src").is_dir()
            else ("-m", "agent_context_hub")
        )
        sync_catalog = SqliteSync(state)
        runtime_identity = RuntimeIdentityService(
            service,
            archives,
            sync_catalog,
            SqliteProbes(state),
            ClaudeProbeCodec(
                sys.executable, entry, layout.root, frozen=bool(getattr(sys, "frozen", False))
            ),
            instance_id,
        )
        client_projects = (
            projects
            if projects is not None
            else LocalClientProjects(
                settings.codex_state, settings.claude_metadata_roots, settings.claude_desktop_ids
            )
        )
        if current_clients is None and isinstance(client_projects, LocalClientProjects):
            current_clients = LocalCurrentClients(client_projects, local_sources)
        native_identity = (
            NativeIdentityService(
                service,
                archives,
                sync_catalog,
                SqliteHooks(state),
                current_clients,
                settings.native_scopes,
                instance_id,
            )
            if current_clients is not None and settings.native_scopes
            else None
        )
        runtime_identity.native = native_identity
        control_prefix = (
            sys.executable.replace("\\", "/"),
            *(() if getattr(sys, "frozen", False) else ("-B", "-X", "utf8", *entry)),
            "--store",
            layout.root.as_posix(),
        )
        controls = ControlService(service, SqliteControls(state), NativeControls(control_prefix))
        recovery_catalog = SqliteRecovery(state)
        sync = SyncService(
            service,
            archives,
            sync_catalog,
            ContextCodec(),
            NativeReceipts(),
            objects,
            FileDeliveries(layout),
            RandomIds(),
            runtime_identity,
            client_projects,
            controls=controls,
            recoveries=recovery_catalog,
            read_copies=ReadCopyService(
                archives, controls, sync_catalog, recovery_catalog, SqliteReadCopies(state)
            ),
        )
        inventory = InventoryService(
            service,
            LocalInventory(client_projects, settings.native_scopes)
            if isinstance(client_projects, LocalClientProjects)
            else ExplicitInventory(current_clients, settings.native_scopes)
            if current_clients is not None and settings.native_scopes
            else UnavailableInventory(),
        )
        legacy_service = LegacyService(
            service,
            sync_catalog,
            SqliteLegacy(state),
            inventory,
            current_clients,
            service.legacy_configuration,
            digest,
            sync._lock,
        )
        if native_identity is not None:
            native_identity.legacy = legacy_service
        native_flow = NativeFlow(native_identity, sync, inventory) if native_identity else None
        if native_identity is not None and native_flow is not None:
            sync.binding_check = native_flow.check_binding
        recovery = (
            RecoveryService(sync, native_identity, recovery_catalog, NativeInheritance())
            if native_identity
            else None
        )
        peer_metadata = LocalPeerMetadata(current_clients) if current_clients is not None else None
        messaging = (
            MessagingPeers(
                SqliteMessagingPeers(state),
                peer_metadata,
                SystemClock(),
                RandomIds(),
                Sha256LeaseDigests(),
                instance_id,
            )
            if peer_metadata is not None
            else None
        )
        peer_verifier = (
            WindowsPeerVerifier(peer_metadata, port, Path.home())
            if peer_metadata is not None
            else None
        )
        acceptance = (
            load_acceptance(settings.messaging_manifest, settings.messaging_sha256 or "", layout)
            if settings.messaging_manifest is not None
            else None
        )
        policy = (
            AcceptancePolicy(acceptance, settings.messaging_sha256 or "") if acceptance else None
        )
        # Candidate profiles are confined to the two frozen acceptance cases. They
        # do not qualify general native behavior or enable the normal default service.
        message_codec = MessageTaskCodec(
            ObserverCapabilities((CompletionMethod.REGISTRY_IDLE,), True) if acceptance else None
        )
        message_tasks = (
            MessagingService(
                messaging,
                SqliteMessages(state, message_codec),
                NativeMessageEvidence(peer_metadata, objects, Path.home()),
                message_codec,
                policy=policy,
            )
            if messaging is not None and peer_metadata is not None
            else None
        )  # B1.4 explicitly enables dispatch only after its client-load/acceptance approval.
        route_profiles = load_profiles(settings.messaging_profiles)
        if settings.messaging_compatibility is not None:
            route_profiles = replace(
                route_profiles,
                compatibility_path=str(settings.messaging_compatibility),
                compatibility_sha256=file_digest(settings.messaging_compatibility)
                if settings.messaging_compatibility.is_file()
                else None,
            )
        from agent_context_hub.infrastructure.runtime.auto_compatibility import (
            AutoQualificationGuard,
        )

        route_secret = secrets.token_urlsafe(32)
        route_guard = AutoQualificationGuard(
            QualificationGuard(
                layout,
                settings.messaging_compatibility,
                settings.messaging_profiles,
                notifier=notice_callback(layout),
            ),
            route_profiles,
            route_secret,
        )
        route_receivers = MessageReceivers(state, instance_id)
        route_directory = (
            InstalledRouteDirectory(current_clients, settings.messaging_projects)
            if isinstance(current_clients, LocalCurrentClients)
            else None
        )
        route_ledger = SqliteMessageRoutes(state)
        session_messaging = (
            SessionMessaging(
                route_directory,
                route_ledger,
                MessageRouteCodec(),
                NativeSessionTransport(
                    route_receivers, route_profiles, objects, qualification=route_guard
                ),
                SystemClock(),
                RandomIds(),
                human_observer=HumanMessageObserver(route_directory, route_ledger),
                read_scope=metadata_scope,
                wake_hooks=True,
                wake_available=lambda: wake_available(layout),
                guard=route_guard,
            )
            if route_directory is not None
            else None
        )
        route_verifier = (
            RouteCallerVerifier(peer_verifier, route_directory, instance_id, capture_identity=True)
            if route_directory is not None and peer_verifier is not None
            else None
        )
        route_contexts = (
            MessageContexts(route_directory, state, archives)
            if route_directory is not None
            else None
        )

        async def generation_references() -> set[str]:
            references: set[str] = set()
            anchors = [
                t.anchor
                for t in await route_ledger.tasks()
                if t.state not in ("reply_received", "cancelled", "abandoned", "not_sent")
            ]
            anchors.extend(
                n.anchor
                for n in await route_ledger.notices()
                if n.state not in ("delivered", "suppressed", "not_sent")
            )
            for anchor in anchors:
                ticket = anchor.get("_ach_qualification")
                if isinstance(ticket, dict) and isinstance(ticket.get("generation"), str):
                    references.add(ticket["generation"])
            return references

        route_guard._references = generation_references
        runtime = Runtime(
            service,
            objects,
            layout,
            instance_id,
            route_secret,
            secrets.token_urlsafe(32),
            port,
            archives,
            sync,
            BrowseService(archives, NativeTextFields()),
            inventory,
            native_identity,
            secrets.token_urlsafe(32),
            native_flow,
            controls,
            recovery,
            legacy_service,
            messaging,
            peer_verifier,
            message_tasks,
            session_messaging,
            route_verifier,
            route_receivers,
            route_contexts,
            route_profiles,
        )
        heartbeat: asyncio.Task[None] | None = None
        collector: asyncio.Task[None] | None = None
        descriptor = layout.child("runtime.json")
        try:
            await service.start()
            # v1 is retained only for historical receipt reads; never resumes old sending.
            if session_messaging is not None:
                await session_messaging.start()
            try:
                await SqliteHooks(state).cleanup(service.clock.now())
                await finish_io(lambda: cleanup_drafts(layout))
            except HubError, OSError:
                service._log("retention_start_failed")
            await sync.recover()
            await finish_io(
                lambda: atomic_write(
                    layout,
                    descriptor,
                    json_bytes(
                        {
                            "format_version": 1,
                            "store_id": store_id,
                            "instance_id": runtime.instance_id,
                            "host": "127.0.0.1",
                            "port": port,
                            "token": runtime.token,
                            "hook_token": runtime.hook_token,
                        }
                    ),
                )
            )

            async def renew() -> None:
                while True:
                    await asyncio.sleep(10)
                    try:
                        await service.refresh_index()
                    except Exception:
                        service._log("index_refresh_failed")

            heartbeat = asyncio.create_task(renew())

            async def collect() -> None:
                while True:
                    try:
                        await archives.poll()
                    except Exception:
                        service._log("archive_scan_failed")
                    await asyncio.sleep(2)

            collector = asyncio.create_task(collect())
            service._log("service_started", instance_id=instance_id, port=port)
            yield runtime
        except BaseException:
            service._log("service_interrupted", instance_id=instance_id)
            raise
        finally:
            service._log("service_stopping", instance_id=instance_id)
            if session_messaging is not None:
                await session_messaging.close()
            if heartbeat is not None:
                heartbeat.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await heartbeat
            if collector is not None:
                collector.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await collector
            if native_flow is not None:
                await native_flow.close()
            if messaging is not None:
                if message_tasks is not None:
                    await message_tasks.close()
                await messaging.close()
            await inventory.close()
            await archives.close()
            await service.close()
            # Hold the OS lock until descriptor removal and database closure finish.
            with contextlib.suppress(OSError, ValueError, KeyError):
                current = json.loads(descriptor.read_text(encoding="utf-8"))
                if current.get("instance_id") == runtime.instance_id:
                    descriptor.unlink()
            service._log("service_stopped", instance_id=instance_id)


async def serve(settings: Settings) -> None:
    # Heavy dependencies load only for the service process, never during a hook invocation.
    import uvicorn

    from agent_context_hub.interfaces.http import create_app

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if sys.platform == "win32":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        listener.bind(("127.0.0.1", settings.port))
        port = listener.getsockname()[1]
        async with assembled(settings, port) as runtime:
            stopping = asyncio.Event()
            server = uvicorn.Server(
                uvicorn.Config(
                    create_app(
                        runtime.service,
                        token=runtime.token,
                        csrf=runtime.csrf,
                        instance_id=runtime.instance_id,
                        port=port,
                        archives=runtime.archives,
                        sync=runtime.sync,
                        browsing=runtime.browsing,
                        store_directory=str(runtime.layout.root),
                        inventory=runtime.inventory,
                        native_identity=runtime.native_identity,
                        hook_token=runtime.hook_token,
                        native_flow=runtime.native_flow,
                        controls=runtime.controls,
                        recovery=runtime.recovery,
                        legacy=runtime.legacy,
                        messaging=runtime.messaging,
                        peer_verifier=runtime.peer_verifier,
                        message_tasks=runtime.message_tasks,
                        session_messaging=runtime.session_messaging,
                        route_verifier=runtime.route_verifier,
                        route_receivers=runtime.route_receivers,
                        route_contexts=runtime.route_contexts,
                        route_profiles=runtime.route_profiles,
                        on_shutdown=stopping.set,
                    ),
                    host="127.0.0.1",
                    port=port,
                    loop="asyncio",
                    http="h11",
                    ws="none",
                    lifespan="off",
                    workers=1,
                    proxy_headers=False,
                    access_log=False,
                    log_config=None,
                    timeout_graceful_shutdown=5,
                )
            )
            serving = asyncio.create_task(server.serve(sockets=[listener]))
            requested = asyncio.create_task(stopping.wait())
            try:
                await asyncio.wait((serving, requested), return_when=asyncio.FIRST_COMPLETED)
                server.should_exit = True
                await serving
            finally:
                requested.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await requested
                if not serving.done():
                    server.should_exit = True
                    await asyncio.shield(serving)
    finally:
        listener.close()
