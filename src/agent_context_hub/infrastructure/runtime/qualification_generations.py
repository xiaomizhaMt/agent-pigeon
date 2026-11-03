"""Immutable native qualification generations and one atomic active pointer."""

import hashlib
import json
import re
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from agent_context_hub.domain.message_routes import RouteError

from .files import atomic_write
from .install_lock import InstallationLock
from .native_versions import file_digest, file_identity
from .paths import StoreLayout
from .route_profiles import RouteProfiles

FORMAT = "ach.native.generation/1"
POINTER = "messaging-active-generation.json"
PREFIX = "messaging-generation-"
HEX = re.compile(r"^[0-9a-f]{64}$")
ANCHOR_KEY = "_ach_qualification"


def canonical_bytes(value: object) -> bytes:
    return (
        json.dumps(
            value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
        )
        + "\n"
    ).encode("utf-8")


def document(path: Path) -> dict[str, Any]:
    before = file_identity(path)
    with path.open("rb") as source:
        raw = source.read(2 * 1024 * 1024 + 1)
    if len(raw) > 2 * 1024 * 1024 or file_identity(path) != before:
        raise RouteError("qualification_changed")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise RouteError("qualification_changed")
    return value


@dataclass(frozen=True)
class Generation:
    identifier: str
    path: Path
    raw: bytes

    def value(self) -> dict[str, Any]:
        return dict(json.loads(self.raw))

    def profile(self) -> RouteProfiles:
        from pydantic import TypeAdapter

        value = TypeAdapter(RouteProfiles).validate_json(
            json.dumps(self.value()["profile"]), strict=True, extra="forbid"
        )
        return replace(
            value, compatibility_path=str(self.path), compatibility_sha256=self.identifier
        )


class GenerationStore:
    def __init__(self, layout: StoreLayout) -> None:
        self.layout = layout
        self.active_path = layout.child(POINTER)
        self._lock = threading.RLock()

    def path(self, identifier: str) -> Path:
        if HEX.fullmatch(identifier) is None:
            raise RouteError("qualification_changed")
        return self.layout.child("manifests", PREFIX + identifier + ".json")

    def load(self, identifier: str) -> Generation:
        path = self.path(identifier)
        before = file_identity(path)
        raw = path.read_bytes()
        if len(raw) > 2 * 1024 * 1024 or hashlib.sha256(raw).hexdigest() != identifier:
            raise RouteError("qualification_changed")
        value = json.loads(raw)
        if (
            not isinstance(value, dict)
            or value.get("format") != FORMAT
            or not isinstance(value.get("code_files"), dict)
            or not isinstance(value.get("code_identities"), dict)
            or not isinstance(value.get("profile"), dict)
            or file_identity(path) != before
        ):
            raise RouteError("qualification_changed")
        return Generation(identifier, path, raw)

    def current(self) -> Generation | None:
        with self._lock:
            if not self.active_path.exists():
                return None
            before = file_identity(self.active_path)
            pointer = document(self.active_path)
            identifier = pointer.get("generation")
            if (
                pointer.get("format") != "ach.native.active/1"
                or not isinstance(identifier, str)
                or pointer.get("sha256") != identifier
                or pointer.get("file") != PREFIX + identifier + ".json"
            ):
                raise RouteError("qualification_changed")
            result = self.load(identifier)
            if file_identity(self.active_path) != before:
                raise RouteError("qualification_changed")
            return result

    def token(self) -> str | None:
        return file_digest(self.active_path) if self.active_path.exists() else None

    def publish(
        self,
        value: dict[str, Any],
        expected_token: str | None,
        *,
        lock_held: bool = False,
        source: str = "manual",
    ) -> Generation:
        if not lock_held:
            with InstallationLock(self.layout):
                return self.publish(value, expected_token, lock_held=True, source=source)
        with self._lock:
            if source not in ("manual", "auto", "migration"):
                raise RouteError("qualification_changed")
            if self.token() != expected_token:
                raise RouteError("qualification_pointer_changed")
            old = self.current()
            if value.get("format") != FORMAT:
                raise RouteError("qualification_changed")
            raw = canonical_bytes(value)
            if old is not None and old.raw == raw:
                return old
            if len(raw) > 2 * 1024 * 1024:
                raise RouteError("qualification_limit")
            identifier = hashlib.sha256(raw).hexdigest()
            path = self.path(identifier)
            if path.exists():
                if path.read_bytes() != raw:
                    raise RouteError("qualification_changed")
            else:
                atomic_write(self.layout, path, raw)
            result = self.load(identifier)
            pointer = {
                "format": "ach.native.active/1",
                "generation": identifier,
                "sha256": identifier,
                "file": path.name,
                "previous": old.identifier if old else None,
                "at": time.time(),
                "source": source,
            }
            atomic_write(self.layout, self.active_path, canonical_bytes(pointer))
            return result

    def prune(self, referenced: set[str], *, retain: int = 50) -> tuple[str, ...]:
        """Only verified files in this feature's namespace; never other manifests."""
        if retain < 50:
            raise RouteError("qualification_retention_invalid")
        with InstallationLock(self.layout), self._lock:
            active = self.current()
            keep = set(referenced)
            if active:
                keep.add(active.identifier)
            valid = []
            for path in self.layout.child("manifests").glob(PREFIX + "*.json"):
                identifier = path.name[len(PREFIX) : -5]
                if HEX.fullmatch(identifier) is None:
                    continue
                try:
                    generation = self.load(identifier)
                    stamp = file_identity(path)
                    valid.append((path.stat().st_mtime_ns, generation, stamp))
                except OSError, ValueError, RouteError:
                    continue  # Corrupt/unknown evidence is never silently deleted.
            valid.sort(key=lambda item: item[0], reverse=True)
            keep.update(item[1].identifier for item in valid[:retain])
            removed = []
            for _, generation, identity in valid:
                if generation.identifier in keep:
                    continue
                if (
                    generation.path.parent != self.layout.child("manifests")
                    or file_identity(generation.path) != identity
                ):
                    raise RouteError("qualification_changed")
                generation.path.unlink()
                removed.append(generation.identifier)
            return tuple(removed)


def legacy_generation(
    compatibility: dict[str, Any],
    profile: RouteProfiles,
    rules: dict[str, Any],
    *,
    code_root: Path,
    config_hash: str | None,
    parent: str | None = None,
    origin: str = "manual",
    evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from dataclasses import asdict

    code = dict(compatibility["code_files"])
    bare = replace(profile, compatibility_path=None, compatibility_sha256=None)
    return {
        "format": FORMAT,
        "enabled": compatibility.get("enabled") is True,
        "code_root": str(code_root),
        "code_files": code,
        "code_identities": {name: file_identity(Path(name)) for name in code},
        "config_sha256": config_hash,
        "profile": asdict(bare),
        "rules": rules,
        "binaries": compatibility.get("binaries", {}),
        "resources": compatibility.get("resources", {}),
        "installed_desktops": compatibility.get("installed_desktops", {}),
        "scheduler_required": compatibility.get("scheduler_required", True),
        "evidence": evidence or {},
    }
