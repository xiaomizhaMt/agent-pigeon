"""Read-only native identity/capability collection, outside permit deadlines."""

import hashlib
import json
import os
import re
import struct
import time
from pathlib import Path
from typing import Any

from agent_context_hub.adapters.native_capabilities import native_method_table
from agent_context_hub.adapters.version_numbers import same_version
from agent_context_hub.domain.errors import HubError
from agent_context_hub.domain.message_routes import RouteError

from .codex_host import image_path
from .native_trust import FAMILIES, PUBLISHERS, signature_facts, trust_identity, trusted_publisher
from .native_versions import file_digest, file_identity, running_native_processes
from .windows_process import ancestry, connection_owner, file_version, process_info, process_sid
from .windows_service import powershell_json

PACKAGE_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$answer = @{}
foreach ($name in @('OpenAI.Codex','Claude')) {
  try {
  $all = @(Get-AppxPackage -Name $name | Where-Object { -not $_.IsResourcePackage })
  if ($all.Count -ne 1) { $answer[$name]=@{count=$all.Count}; continue }
  $p=$all[0]
  $manifest=Get-AppxPackageManifest -Package $p.PackageFullName
  $nodes=$manifest.SelectNodes("//*[local-name()='Protocol']")
  $protocols=@($nodes | ForEach-Object { [string]$_.Name })
  $answer[$name]=@{count=1;path=[string]$p.InstallLocation;version=[string]$p.Version;
    family=[string]$p.PackageFamilyName;publisher=[string]$p.Publisher;
    signature_kind=[string]$p.SignatureKind;ok=([int]$p.Status -eq 0);
    development=[bool]$p.IsDevelopmentMode;protocols=$protocols}
  } catch { $answer[$name]=@{count=0} }
}
$answer | ConvertTo-Json -Depth 6 -Compress
"""


def _packaged_codex_cli(cli: Path, desktop: Path) -> bool:
    # Layout only. The caller still verifies the installed package, signatures,
    # file identities and process ownership before admitting this source.
    return (
        any(part.casefold() == "windowsapps" for part in desktop.parts)
        and desktop.parent.name.casefold() == "app"
        and desktop.name.casefold() == "chatgpt.exe"
        and cli == desktop.parent / "resources" / "codex.exe"
    )


def rules_from_binaries(binaries: dict[str, Any]) -> dict[str, Any]:
    codex = Path(str(binaries["codex_cli"]["path"]))
    claude = Path(str(binaries["claude_cli"]["path"]))
    parts = list(claude.parts)
    indices = [i for i, part in enumerate(parts) if part.casefold() == "claude-code"]
    if len(indices) != 1:
        raise RouteError("native_layout_unverified")
    codex_root: str | None
    if any(part.casefold() == "windowsapps" for part in codex.parts):
        desktop = Path(str(binaries["codex_desktop"]["path"]))
        if not _packaged_codex_cli(codex, desktop):
            raise RouteError("native_layout_unverified")
        codex_root = None
    else:
        if codex.parent.parent.name.casefold() != "bin":
            raise RouteError("native_layout_unverified")
        codex_root = str(codex.parent.parent)
    roots = {"codex": codex_root, "claude": str(Path(*parts[: indices[0] + 1]))}
    return {
        name: {"publisher": PUBLISHERS[name], "family": FAMILIES[name], "cli_root": roots[name]}
        for name in ("codex", "claude")
    }


def allowed_cli(path: str, endpoint: str, rules: dict[str, Any]) -> bool:
    try:
        cli_root = rules[endpoint]["cli_root"]
        if cli_root is None:
            return False
        value = Path(path)
        file_identity(value)
        root = Path(str(cli_root))
        relative = value.relative_to(root)
        parts = relative.parts
        if endpoint == "codex":
            return (
                len(parts) == 2
                and parts[-1].casefold() == "codex.exe"
                and re.fullmatch(r"[0-9a-fA-F]{8,64}", parts[0]) is not None
            )
        return (
            len(parts) == 3
            and parts[-1].casefold() == "claude.exe"
            and re.fullmatch(r"[0-9a-fA-F]{8,64}", parts[1]) is not None
            and same_version(parts[0], file_version(path))
        )
    except OSError, ValueError, RouteError:
        return False


def context_key(context: dict[str, Any]) -> str:
    # The MCP connection owner has independently been checked. A background scan
    # of the same CLI/desktop pair can supply its public signature evidence.
    stable = {k: context.get(k) for k in ("endpoint", "cli", "desktop")}
    return hashlib.sha256(json.dumps(stable, sort_keys=True).encode()).hexdigest()


def checked_package(endpoint: str, installed: dict[str, Any]) -> dict[str, Any]:
    name = "OpenAI.Codex" if endpoint == "codex" else "Claude"
    package = installed.get(name, {})
    if package.get("count") != 1:
        raise RouteError("client_update_waiting")
    if (
        package.get("family") != FAMILIES[endpoint]
        or package.get("development") is not False
        or package.get("ok") is not True
        or not any(part.casefold() == "windowsapps" for part in Path(package["path"]).parts)
    ):
        raise RouteError("native_package_unverified")
    return dict(package)


def failure_state(code: str) -> str:
    return (
        "maintenance"
        if code
        in {
            "native_publisher_unverified",
            "native_package_unverified",
            "native_layout_unverified",
            "native_method_table_unrecognized",
            "native_method_table_conflict",
            "native_method_versions_unsupported",
            "peer_protocol_unsupported",
            "version_format_unknown",
            "certificate_subject_unverified",
        }
        else "waiting"
    )


def process_context(endpoint: str, owner: int) -> dict[str, Any]:
    chain = ancestry(owner, until="chatgpt.exe") if endpoint == "codex" else ancestry(owner)
    own_sid = process_sid(os.getpid())
    desktop_name = "chatgpt.exe" if endpoint == "codex" else "claude.exe"
    cli_name = "codex.exe" if endpoint == "codex" else "claude.exe"
    cli = desktop = None
    for item in chain:
        if item.name not in (cli_name, desktop_name):
            continue
        path = image_path(item.pid)
        is_package = any(part.casefold() == "windowsapps" for part in Path(path).parts)
        if cli is None and item.name == cli_name and (endpoint == "codex" or not is_package):
            cli = item
        if item.name == desktop_name and is_package:
            desktop = item
            break
    if not chain or cli is None or desktop is None:
        raise RouteError("native_process_identity_unverified")
    if endpoint == "codex":
        cli_path = Path(image_path(cli.pid))
        if any(part.casefold() == "windowsapps" for part in cli_path.parts) and not (
            _packaged_codex_cli(cli_path, Path(image_path(desktop.pid)))
        ):
            raise RouteError("native_process_identity_unverified")
    if any(process_sid(item.pid) != own_sid for item in (chain[0], cli, desktop)):
        raise RouteError("native_process_identity_unverified")
    result: dict[str, Any] = {"endpoint": endpoint, "observed_at": time.time()}
    for name, item in (("owner", chain[0]), ("cli", cli), ("desktop", desktop)):
        path = image_path(item.pid)
        result[name] = {
            "pid": item.pid,
            "started_at": item.started_at,
            "path": path,
            "version": item.version,
            "identity": trust_identity(Path(path)),
        }
        if process_info(item.pid) != item:
            raise RouteError("native_process_identity_unverified")
    return result


def connection_context(endpoint: str, port: int, server_port: int) -> dict[str, Any]:
    return process_context(endpoint, connection_owner(port, server_port))


def protocol_sources(desktop: Path) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]]:
    path = desktop.parent / "resources/app.asar"
    before = file_identity(path)
    sources, hashes = [], []
    with path.open("rb") as stream:
        _, header_size, _, length = struct.unpack("<4I", stream.read(16))
        if not 0 < length <= 32 * 1024 * 1024:
            raise RouteError("native_method_table_unrecognized")
        header = json.loads(stream.read(length))
        entries = header["files"][".vite"]["files"]["build"]["files"]
        for name, entry in entries.items():
            if (
                not name.endswith(".js")
                or "offset" not in entry
                or not 0 <= entry["size"] <= 16 * 1024 * 1024
            ):
                continue
            stream.seek(8 + header_size + int(entry["offset"]))
            raw = stream.read(entry["size"])
            if len(raw) != entry["size"]:
                raise RouteError("native_method_table_unrecognized")
            if (
                b"thread-owner-discovery" in raw
                or b"codex-ipc" in raw
                or b"case`threads`:" in raw
                or name.startswith("main-")
            ):
                sources.append(raw.decode("utf-8"))
                hashes.append((".vite/build/" + name, hashlib.sha256(raw).hexdigest()))
    if file_identity(path) != before or len(sources) > 32:
        raise RouteError("binary_changed_during_read")
    return tuple(sources), tuple(sorted(hashes))


class NativeInspector:
    def __init__(self, rules: dict[str, Any], home: Path | None = None) -> None:
        self.rules, self.home = rules, home or Path.home()
        self.signatures: dict[str, dict[str, Any]] = {}
        self._protocol: dict[str, tuple[list[int], dict[str, Any]]] = {}

    def _sign(self, paths: list[Path]) -> None:
        pending = []
        for path in paths:
            key = os.path.normcase(str(path))
            old = self.signatures.get(key)
            if (
                old is None
                or old.get("identity") != trust_identity(path)
                or (old.get("status") != "Valid" and time.time() - old.get("checked_at", 0) > 10)
            ):
                pending.append(path)
        for start in range(0, len(pending), 8):
            self.signatures.update(signature_facts(pending[start : start + 8]))

    def _file(self, path: Path, endpoint: str) -> dict[str, Any]:
        key = os.path.normcase(str(path))
        self._sign([path])
        value = dict(self.signatures[key])
        if not trusted_publisher(value, endpoint):
            code = (
                "signature_evidence_waiting"
                if value.get("status") == "UnknownError"
                else "native_publisher_unverified"
            )
            raise RouteError(code)
        value["version"] = file_version(str(path))
        return value

    def inspect_context(self, context: dict[str, Any], packages: dict[str, Any]) -> dict[str, Any]:
        endpoint = context.get("endpoint")
        if endpoint not in ("codex", "claude"):
            raise RouteError("native_process_identity_unverified")
        cli, desktop = context["cli"], context["desktop"]
        package = packages[endpoint]
        if (
            endpoint == "codex"
            and _packaged_codex_cli(Path(cli["path"]), Path(desktop["path"]))
            and Path(desktop["path"]) != Path(package["path"]) / "app" / "ChatGPT.exe"
        ):
            # An older, internally consistent packaged process pair must wait for
            # restart; it is not a broken layout in the newly installed package.
            raise RouteError("client_update_waiting")
        if not allowed_cli(cli["path"], endpoint, self.rules) and not (
            endpoint == "codex"
            and _packaged_codex_cli(
                Path(cli["path"]), Path(package["path"]) / "app" / "ChatGPT.exe"
            )
        ):
            raise RouteError("native_layout_unverified")
        executable = "ChatGPT.exe" if endpoint == "codex" else "claude.exe"
        if Path(desktop["path"]) != Path(package["path"]) / "app" / executable:
            raise RouteError("client_update_waiting")
        found = {"endpoint": endpoint, "observed_at": context["observed_at"]}
        for role, before in (("cli", cli), ("desktop", desktop)):
            fact = self._file(Path(before["path"]), endpoint)
            if fact["identity"] != before["identity"]:
                raise RouteError("native_process_identity_unverified")
            found[role] = {**fact, "pid": before["pid"], "started_at": before["started_at"]}
        return found

    def inspect_new_source(self, context: dict[str, Any]) -> dict[str, Any]:
        endpoint = context["endpoint"]
        package = checked_package(endpoint, powershell_json(PACKAGE_SCRIPT, {}))
        return self.inspect_context(context, {endpoint: package})

    def collect(self, contexts: tuple[dict[str, Any], ...] = ()) -> dict[str, Any]:
        installed = powershell_json(PACKAGE_SCRIPT, {})
        snapshot: dict[str, Any] = {
            "at": time.time(),
            "endpoints": {},
            "sessions": {},
            "sources": {},
            "runtime_contexts": {"codex": [], "claude": []},
        }
        packages: dict[str, Any] = {}
        for endpoint, executable, scheme in (
            ("codex", "ChatGPT.exe", "codex"),
            ("claude", "claude.exe", "claude"),
        ):
            state: dict[str, Any] = {
                "identity": "waiting",
                "receive": "waiting",
                "wake": "waiting",
                "reason": "client_update_waiting",
            }
            snapshot["endpoints"][endpoint] = state
            try:
                package = checked_package(endpoint, installed)
                packages[endpoint] = package
                desktop = Path(package["path"]) / "app" / executable
                fact = self._file(desktop, endpoint)
                state.update(identity="ready", desktop=fact, package=package, reason=None)
                state["wake"] = "ready" if scheme in package.get("protocols", []) else "maintenance"
                if endpoint == "codex":
                    asar = desktop.parent / "resources/app.asar"
                    identity = file_identity(asar)
                    previous = self._protocol.get(str(asar))
                    if previous is None or previous[0] != identity:
                        sources, hashes = protocol_sources(desktop)
                        methods = native_method_table(sources)
                        previous = (
                            identity,
                            {
                                "methods": methods,
                                "module_hashes": hashes,
                                "resource_path": str(asar),
                                "resource_sha256": file_digest(asar),
                            },
                        )
                        self._protocol[str(asar)] = previous
                    state.update(previous[1], receive="ready")
                else:
                    state["receive"] = "ready"  # Per-dialog CLI/protocol is checked below.
            except RouteError as error:
                state["reason"] = error.code
                state["receive"] = failure_state(error.code)
                if state["identity"] != "ready":
                    state["identity"] = state["receive"]
            except OSError, ValueError, KeyError, TypeError, HubError:
                state["reason"] = "identity_evidence_waiting"

        processes = running_native_processes()
        for endpoint in ("codex", "claude"):
            verified = {}
            for pid, _ in processes.get(endpoint + "_cli", ()):
                try:
                    context = process_context(endpoint, pid)
                    proof = self.inspect_context(context, packages)
                    verified[proof["cli"]["path"]] = proof["cli"]
                    snapshot["runtime_contexts"][endpoint].append(context)
                    snapshot["sources"][context_key(context)] = {"state": "ready", "proof": proof}
                except RouteError as error:
                    if endpoint == "codex" and failure_state(error.code) == "maintenance":
                        snapshot["endpoints"][endpoint].update(
                            identity="maintenance",
                            receive="maintenance",
                            wake="maintenance",
                            reason=error.code,
                        )
                    continue
                except OSError, ValueError, KeyError, TypeError, HubError:
                    continue
            snapshot["endpoints"][endpoint]["cli_files"] = [verified[p] for p in sorted(verified)]
        for pid, _ in processes.get("claude_cli", ()):
            key: str | None = None
            try:
                context = process_context("claude", pid)
                path = self.home / ".claude/sessions" / (str(pid) + ".json")
                before = file_identity(path)
                with path.open("rb") as stream:
                    raw = stream.read(65_537)
                if len(raw) > 65_536 or file_identity(path) != before:
                    raise RouteError("identity_evidence_waiting")
                registration = json.loads(raw)
                host, native = registration.get("hostSessionId"), registration.get("sessionId")
                if (
                    registration.get("pid") != pid
                    or registration.get("entrypoint") != "claude-desktop"
                    or not isinstance(host, str)
                    or not isinstance(native, str)
                ):
                    continue
                key = "claude:" + host
                value: dict[str, Any] = {
                    "identity": "waiting",
                    "receive": "waiting",
                    "reason": None,
                    "session_id": key,
                    "native_id": native,
                    "pid": pid,
                }
                if key in snapshot["sessions"]:
                    snapshot["sessions"][key] = {**value, "reason": "native_session_ambiguous"}
                    continue
                snapshot["sessions"][key] = value
                proof = self.inspect_context(context, packages)
                if not same_version(registration.get("version"), proof["cli"]["version"]):
                    raise RouteError("version_format_unknown")
                value.update(
                    identity="ready",
                    proof=proof,
                    context=context,
                    registry_version=registration["version"],
                )
                if (
                    type(registration.get("peerProtocol")) is not int
                    or registration["peerProtocol"] != 1
                ):
                    value.update(receive="maintenance", reason="peer_protocol_unsupported")
                else:
                    value.update(receive="ready", protocol=1)
            except RouteError as error:
                if key is not None and key in snapshot["sessions"]:
                    snapshot["sessions"][key].update(
                        identity=failure_state(error.code),
                        receive=failure_state(error.code),
                        reason=error.code,
                    )
            except OSError, ValueError, KeyError, TypeError, HubError:
                continue
        for context in contexts:
            key = context_key(context)
            try:
                snapshot["sources"][key] = {
                    "state": "ready",
                    "proof": self.inspect_context(context, packages),
                }
            except RouteError as error:
                snapshot["sources"][key] = {
                    "state": failure_state(error.code),
                    "reason": error.code,
                }
            except OSError, ValueError, KeyError, TypeError, HubError:
                snapshot["sources"][key] = {
                    "state": "waiting",
                    "reason": "identity_evidence_waiting",
                }
        return snapshot
