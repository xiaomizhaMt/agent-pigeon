"""Agent Pigeon runtime: shared storage/readers and peer messaging only."""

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

from agent_context_hub.adapters.route_envelope import MessageRouteCodec
from agent_context_hub.adapters.search import NativeTextFields
from agent_context_hub.application.archives import ArchiveService
from agent_context_hub.application.browsing import BrowseService
from agent_context_hub.application.client_ports import CurrentClients
from agent_context_hub.application.project_ports import ClientProjects
from agent_context_hub.application.service import HubService
from agent_context_hub.application.session_messaging import SessionMessaging
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.endpoints.antigravity.reader import AntigravityRecords
from agent_context_hub.endpoints.registry import EndpointRegistry, builtins
from agent_context_hub.infrastructure.client_projects import LocalClientProjects, metadata_scope
from agent_context_hub.infrastructure.native_clients import LocalCurrentClients
from agent_context_hub.infrastructure.runtime.antigravity_bridge import AntigravityBridge
from agent_context_hub.infrastructure.runtime.auto_compatibility import AutoQualificationGuard
from agent_context_hub.infrastructure.runtime.claude_peer import (
    LocalPeerMetadata,
    WindowsPeerVerifier,
)
from agent_context_hub.infrastructure.runtime.claude_wake_install import available as wake_available
from agent_context_hub.infrastructure.runtime.compatibility import (
    QualificationGuard,
    notice_callback,
)
from agent_context_hub.infrastructure.runtime.config import Settings
from agent_context_hub.infrastructure.runtime.files import atomic_write, finish_io, json_bytes
from agent_context_hub.infrastructure.runtime.human_observer import HumanMessageObserver
from agent_context_hub.infrastructure.runtime.instance import StoreInstance
from agent_context_hub.infrastructure.runtime.message_contexts import MessageContexts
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
from agent_context_hub.infrastructure.storage.message_receivers import MessageReceivers
from agent_context_hub.infrastructure.storage.message_routes import SqliteMessageRoutes
from agent_context_hub.infrastructure.storage.objects import FileObjects
from agent_context_hub.infrastructure.storage.sqlite import SqliteState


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
    browsing: BrowseService
    hook_token: str
    session_messaging: SessionMessaging | None = None
    peer_verifier: WindowsPeerVerifier | None = None
    route_verifier: RouteCallerVerifier | None = None
    route_receivers: MessageReceivers | None = None
    route_contexts: MessageContexts | None = None
    route_profiles: RouteProfiles = RouteProfiles()
    endpoint_registry: EndpointRegistry | None = None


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
    native_enabled: bool = True,
) -> AsyncIterator[Runtime]:
    if settings.messaging_manifest is not None:
        raise HubError(ErrorCode.CONFIGURATION)
    layout = StoreLayout.resolve(settings.store, application_root=application_root())
    await asyncio.to_thread(layout.initialize)
    with StoreInstance(layout):
        store_id = await finish_io(lambda: _identity(layout))
        state = SqliteState(layout, store_id)
        service = HubService(state, SystemClock(), RandomIds(), FileDiagnostics(layout))
        objects = FileObjects(layout)
        ag_records = AntigravityRecords(settings.antigravity_sessions)
        extension = AntigravityBridge(ag_records, port) if settings.antigravity_sessions else None
        local_sources = LocalSources(
            settings.source_roots, forbidden=layout.root, registry=builtins(antigravity=ag_records)
        )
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
        client_projects = projects
        if native_enabled:
            if client_projects is None:
                client_projects = LocalClientProjects(
                    settings.codex_state,
                    settings.claude_metadata_roots,
                    settings.claude_desktop_ids,
                )
            if current_clients is None and isinstance(client_projects, LocalClientProjects):
                current_clients = LocalCurrentClients(client_projects, local_sources)
        peer_metadata = (
            LocalPeerMetadata(current_clients) if native_enabled and current_clients else None
        )
        peer_verifier = (
            WindowsPeerVerifier(peer_metadata, port, Path.home()) if peer_metadata else None
        )
        relay = settings.messaging_codex_relay
        profiles = load_profiles(settings.messaging_profiles)
        if settings.messaging_compatibility is not None:
            profiles = replace(
                profiles,
                compatibility_path=str(settings.messaging_compatibility),
                compatibility_sha256=file_digest(settings.messaging_compatibility)
                if settings.messaging_compatibility.is_file()
                else None,
            )
        secret = secrets.token_urlsafe(32)
        guard = AutoQualificationGuard(
            QualificationGuard(
                layout,
                settings.messaging_compatibility,
                settings.messaging_profiles,
                notifier=notice_callback(layout),
            ),
            profiles,
            secret,
            relay=relay,
            extension=extension,
        )
        receivers = MessageReceivers(state, instance_id)
        directory = (
            InstalledRouteDirectory(
                current_clients, settings.messaging_projects, extension=extension,
            )
            if native_enabled and isinstance(current_clients, LocalCurrentClients)
            else None
        )
        ledger = SqliteMessageRoutes(state)
        messaging = (
            SessionMessaging(
                directory,
                ledger,
                MessageRouteCodec(relay_source=relay.executor if relay else None),
                NativeSessionTransport(
                    receivers, profiles, objects, qualification=guard,
                    relay=relay, extension=extension,
                ),
                SystemClock(),
                RandomIds(),
                human_observer=HumanMessageObserver(directory, ledger),
                read_scope=metadata_scope,
                wake_hooks=True,
                wake_available=lambda: wake_available(layout),
                guard=guard,
            )
            if directory
            else None
        )
        verifier = (
            RouteCallerVerifier(
                peer_verifier, directory, instance_id,
                capture_identity=True, extension=extension,
                relay_source=relay.executor if relay else None,
            )
            if directory and peer_verifier
            else None
        )
        contexts = (
            MessageContexts(directory, state, archives, registry=local_sources.registry)
            if directory else None
        )

        async def generation_references() -> set[str]:
            anchors = [
                t.anchor
                for t in await ledger.tasks()
                if t.state not in ("reply_received", "cancelled", "abandoned", "not_sent")
            ]
            anchors.extend(
                n.anchor
                for n in await ledger.notices()
                if n.state not in ("delivered", "suppressed", "not_sent")
            )
            return {
                ticket["generation"]
                for anchor in anchors
                if isinstance((ticket := anchor.get("_ach_qualification")), dict)
                and isinstance(ticket.get("generation"), str)
            }

        guard._references = generation_references
        runtime = Runtime(
            service,
            objects,
            layout,
            instance_id,
            secret,
            secrets.token_urlsafe(32),
            port,
            archives,
            BrowseService(archives, NativeTextFields()),
            secrets.token_urlsafe(32),
            messaging,
            peer_verifier,
            verifier,
            receivers,
            contexts,
            profiles,
            local_sources.registry,
        )
        descriptor = layout.child("runtime.json")
        try:
            await service.start()
            if messaging is not None:
                released = await messaging.start()
                service._log("legacy_chain_quota_pauses_released", count=released)
            await finish_io(
                lambda: atomic_write(
                    layout,
                    descriptor,
                    json_bytes(
                        {
                            "format_version": 1,
                            "store_id": store_id,
                            "instance_id": instance_id,
                            "host": "127.0.0.1",
                            "port": port,
                            "token": runtime.token,
                            "hook_token": runtime.hook_token,
                        }
                    ),
                )
            )
            service._log("service_started", instance_id=instance_id, port=port)
            yield runtime
        except BaseException:
            service._log("service_interrupted", instance_id=instance_id)
            raise
        finally:
            service._log("service_stopping", instance_id=instance_id)
            if messaging is not None:
                await messaging.close()
            await archives.close()
            await service.close()
            with contextlib.suppress(OSError, ValueError, KeyError):
                current = json.loads(descriptor.read_text(encoding="utf-8"))
                if current.get("instance_id") == instance_id:
                    descriptor.unlink()
            service._log("service_stopped", instance_id=instance_id)


async def serve(settings: Settings) -> None:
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
                        browsing=runtime.browsing,
                        store_directory=str(runtime.layout.root),
                        hook_token=runtime.hook_token,
                        session_messaging=runtime.session_messaging,
                        route_verifier=runtime.route_verifier,
                        route_receivers=runtime.route_receivers,
                        route_contexts=runtime.route_contexts,
                        route_profiles=runtime.route_profiles,
                        endpoint_registry=runtime.endpoint_registry,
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
