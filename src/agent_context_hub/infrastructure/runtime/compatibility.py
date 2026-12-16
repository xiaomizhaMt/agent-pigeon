"""Fail-closed qualification checks and a durable, deduplicated upgrade report."""

import asyncio
import hashlib
import json
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import cast

from agent_context_hub.adapters.message_rounds import obj
from agent_context_hub.domain.endpoints import MANAGED_PARTS
from agent_context_hub.domain.message_routes import RouteError

from .b_state import source_command
from .files import atomic_write, json_bytes
from .native_versions import file_digest, file_identity, installed_desktops, running_images
from .paths import StoreLayout


def read_document(path: Path, limit: int = 2 * 1024 * 1024) -> dict[str, object]:
    file_identity(path)
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise RouteError("configuration_limit")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise RouteError("configuration")
    return cast(dict[str, object], value)


def verify_worker_qualification(path: str | None, expected: str | None) -> None:
    if path is None:
        return  # Inert legacy/test profile; production bootstrap requires the guard.
    p = Path(path)
    if not expected or file_digest(p) != expected:
        raise RouteError("qualification_changed")
    doc = read_document(p)
    if doc.get("enabled") is not True:
        raise RouteError("qualification_changed")
    if doc.get("format") == "ach.native.generation/1":
        from .generation_integrity import verify_code

        verify_code(doc)
        return  # Native I/O additionally requires its signed, target-bound permit.
    identities = obj(doc.get("file_identities"))
    if not identities:
        raise RouteError("qualification_changed")
    for filename, identity in identities.items():
        if file_identity(Path(filename)) != identity:
            raise RouteError("qualification_changed")
    binaries = obj(doc.get("binaries"))
    live = running_images()
    for role, value in binaries.items():
        paths = live.get(role, ())
        wanted = os.path.normcase(str(obj(value).get("path", "")))
        if paths and paths != (wanted,):
            raise RouteError("qualification_changed")


class QualificationGuard:
    def __init__(
        self,
        layout: StoreLayout,
        path: Path | None,
        profile_path: Path | None,
        *,
        notifier: Callable[[str, str], None] | None = None,
    ) -> None:
        self.layout, self.path, self.profile_path = layout, path, profile_path
        self.notifier = notifier
        self._lock = asyncio.Lock()
        self._digests: dict[str, tuple[list[int], str]] = {}
        self._last_full = 0.0
        self._packages: dict[str, dict[str, str]] = {}
        self._origin_verified = False
        self._live: dict[str, tuple[str, ...]] = {}
        self._difference: object = None
        self._event: str | None = None
        self._view: dict[str, object] = {
            "state": "unconfigured",
            "sending_paused": True,
            "reason": None,
            "event_id": None,
            "observed_at": None,
            "summary": "尚未配置正式原生资格。",
            "recheck_command": source_command(
                "--store", str(layout.root), "upgrade", "inspect", "--json"
            ),
            "baseline": [],
            "current": [],
        }
        event_file = layout.child("b-upgrade-status.json")
        if event_file.is_file():
            try:
                self._event = cast(str | None, read_document(event_file).get("event_id"))
            except OSError, ValueError, RouteError:
                pass

    def view(self) -> dict[str, object]:
        return dict(self._view)

    def _digest(self, path: str) -> str:
        p = Path(path)
        key = os.path.normcase(path)
        identity = file_identity(p)
        previous = self._digests.get(key)
        if previous is None or previous[0] != identity:
            previous = identity, file_digest(p)
            self._digests[key] = previous
        return previous[1]

    def _inspect(self) -> tuple[dict[str, object], str | None]:
        self._difference = None
        if self.path is None or self.profile_path is None:
            return {}, "compatibility_unavailable"
        doc = read_document(self.path)
        if doc.get("enabled") is not True:
            return doc, "compatibility_disabled"
        if doc.get("scheduler_required") is True and not self._origin_verified:
            from .windows_service import scheduler_origin

            scheduler_origin()
            self._origin_verified = True
        profile_hash = self._digest(str(self.profile_path))
        if profile_hash != doc.get("profile_sha256"):
            self._difference = [str(self.profile_path), profile_hash]
            return doc, "profile_changed"
        binaries, code = obj(doc.get("binaries")), obj(doc.get("code_files"))
        if (
            set(binaries) != {"codex_cli", "codex_desktop", "claude_cli", "claude_desktop"}
            or not code
        ):
            return doc, "compatibility_unavailable"
        expected_packages = obj(doc.get("installed_desktops"))
        if expected_packages:
            if time.monotonic() - self._last_full >= 30:
                self._packages = installed_desktops()
                self._last_full = time.monotonic()
            if self._packages != expected_packages:
                self._difference = self._packages
                return doc, "version_changed"
        # Image inventory is bounded and cheap (Toolhelp), checked before each permission.
        self._live = running_images()
        for role, value in binaries.items():
            item = obj(value)
            path = str(item.get("path", ""))
            live = self._live.get(role, ())
            if live and live != (os.path.normcase(path),):
                self._difference = [role, list(live)]
                return doc, "version_changed"
            try:
                if self._digest(path) != item.get("sha256"):
                    self._difference = [path, self._digest(path)]
                    return doc, "version_changed"
            except OSError:
                self._difference = [path, "unavailable"]
                return doc, "version_changed"
        for path, expected in obj(doc.get("resources")).items():
            try:
                if self._digest(path) != expected:
                    self._difference = [path, self._digest(path)]
                    return doc, "version_changed"
            except OSError:
                self._difference = [path, "unavailable"]
                return doc, "version_changed"
        for path, expected in code.items():
            try:
                if self._digest(path) != expected:
                    self._difference = [path, self._digest(path)]
                    return doc, "code_changed"
            except OSError:
                self._difference = [path, "unavailable"]
                return doc, "code_changed"
        return doc, None

    async def check(self) -> bool:
        async with self._lock:
            if self.path is None:
                return False
            try:
                doc, reason = await asyncio.to_thread(self._inspect)
            except Exception:
                doc, reason = {}, "compatibility_unavailable"
            baseline = [
                {
                    "component": role,
                    "path": obj(v).get("path", ""),
                    "version": obj(v).get("display_version", obj(v).get("version")),
                    "sha256": obj(v).get("sha256", ""),
                }
                for role, v in obj(doc.get("binaries")).items()
            ]
            current = [
                {
                    "component": role,
                    "path": path,
                    "version": None,
                    "sha256": self._digests.get(os.path.normcase(path), ([], ""))[1],
                }
                for role, paths in self._live.items()
                for path in paths
            ]
            summary = (
                "当前精确版本与代码资格可用。"
                if reason is None
                else (
                    "Agent Pigeon 已暂停新投递："
                    + reason
                    + "。请将 upgrade report 的摘要交给 Codex 核对适配。"
                )
            )
            stamp = hashlib.sha256(json_bytes([reason, baseline, self._difference])).hexdigest()
            self._view = {
                "state": "ready" if reason is None else "paused",
                "sending_paused": reason is not None,
                "reason": reason,
                "event_id": stamp if reason else None,
                "observed_at": time.time(),
                "summary": summary,
                "recheck_command": source_command(
                    "--store", str(self.layout.root), "upgrade", "inspect", "--json"
                ),
                "baseline": baseline,
                "current": current,
            }
            if reason and stamp != self._event:
                await asyncio.to_thread(
                    atomic_write,
                    self.layout,
                    self.layout.child("b-upgrade-status.json"),
                    json_bytes(self._view),
                )
                self._event = stamp
                if self.notifier and reason not in (
                    "compatibility_disabled",
                    "compatibility_unavailable",
                ):
                    self.notifier("Agent Pigeon 需要升级核对", summary)
            elif reason is None and self._event is not None:
                await asyncio.to_thread(
                    atomic_write,
                    self.layout,
                    self.layout.child("b-upgrade-status.json"),
                    json_bytes(self._view),
                )
                self._event = None
            return reason is None


def installation_view(layout: StoreLayout) -> dict[str, object]:
    try:
        value = read_document(layout.child("b-installation.json"))
        parts = obj(value.get("parts"))
        applied = {
            key: obj(parts.get(key)).get("state") == "installed"
            for key in MANAGED_PARTS
        }
        return {
            "state": "installed"
            if all(applied.values())
            else "partial"
            if any(applied.values())
            else "disabled",
            "parts": applied,
        }
    except OSError, ValueError, RouteError:
        return {"state": "unmanaged", "parts": dict.fromkeys(MANAGED_PARTS, False)}


def notice_callback(layout: StoreLayout) -> Callable[[str, str], None] | None:
    from .desktop_notice import notify

    state_file = layout.child("b-installation.json")
    try:
        if not state_file.is_file() or read_document(state_file).get("notifications") is not True:
            return None
    except OSError, ValueError, RouteError:
        return None

    def open_panel() -> None:
        import webbrowser

        from .client import connection

        try:
            webbrowser.open(connection(layout).base_url + "/#/messaging")
        except Exception:
            pass

    return lambda title, text: notify(title, text, open_panel)
