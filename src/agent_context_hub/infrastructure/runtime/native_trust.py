"""Bounded Windows signature checks; public certificate facts only, never credentials."""

import base64
import ctypes
import os
import time
from ctypes import wintypes as w
from pathlib import Path
from typing import Any

from agent_context_hub.adapters.certificate_subject import subject_names

from agent_context_hub.domain.message_routes import RouteError

from .native_versions import file_digest, file_identity
from .windows_service import powershell_json

PUBLISHERS = {"codex": "OpenAI OpCo, LLC", "claude": "Anthropic, PBC"}
FAMILIES = {"codex": "OpenAI.Codex_2p2nqsd0c76g0", "claude": "Claude_pzs8sxrjxfjjc"}

SIGNATURE_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$module=[IO.Path]::Combine($PSHOME,'Modules','Microsoft.PowerShell.Security')
Import-Module ([IO.Path]::Combine($module,'Microsoft.PowerShell.Security.psd1')) -ErrorAction Stop
$p = [Console]::In.ReadToEnd() | ConvertFrom-Json
$items = @()
foreach ($path in $p.paths) {
  $s = Get-AuthenticodeSignature -LiteralPath ([string]$path)
  $der = $null
  if ($null -ne $s.SignerCertificate) {
    $der = [Convert]::ToBase64String($s.SignerCertificate.SubjectName.RawData)
  }
  $items += @{path=[string]$path;status=[string]$s.Status;kind=[string]$s.SignatureType;
    subject_der=$der;thumbprint=[string]$s.SignerCertificate.Thumbprint}
}
@{items=$items} | ConvertTo-Json -Depth 5 -Compress
"""


def trust_identity(path: Path) -> list[int]:
    """Volume/file identity plus size/time; use an open handle for Windows file ID."""
    before = file_identity(path)
    if os.name != "nt":
        return [path.stat().st_dev, *before]
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateFileW.argtypes = [
        w.LPCWSTR,
        w.DWORD,
        w.DWORD,
        ctypes.c_void_p,
        w.DWORD,
        w.DWORD,
        w.HANDLE,
    ]
    api.CreateFileW.restype = w.HANDLE
    api.CloseHandle.argtypes = [w.HANDLE]
    api.GetFileInformationByHandleEx.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
    api.GetFileInformationByHandleEx.restype = w.BOOL

    class FileId(ctypes.Structure):
        _fields_ = [("volume", ctypes.c_ulonglong), ("identifier", ctypes.c_ubyte * 16)]

    handle = api.CreateFileW(str(path), 0x80, 7, None, 3, 0x80, None)
    if handle == w.HANDLE(-1).value:
        raise RouteError("identity_evidence_waiting")
    try:
        value = FileId()
        if not api.GetFileInformationByHandleEx(
            handle, 18, ctypes.byref(value), ctypes.sizeof(value)
        ):
            raise RouteError("identity_evidence_waiting")
        identity = [
            int(value.volume),
            int.from_bytes(bytes(value.identifier), "little"),
            before[1],
            before[2],
        ]
    finally:
        api.CloseHandle(handle)
    if file_identity(path) != before:
        raise RouteError("binary_changed_during_read")
    return identity


def signature_facts(paths: list[Path]) -> dict[str, dict[str, Any]]:
    if not 0 < len(paths) <= 8:
        raise RouteError("signature_batch_limit")
    unique = {os.path.normcase(str(path)): path for path in paths}
    identities = {key: trust_identity(path) for key, path in unique.items()}
    rows = powershell_json(SIGNATURE_SCRIPT, {"paths": list(unique)}).get("items")
    if not isinstance(rows, list) or len(rows) != len(unique):
        raise RouteError("signature_evidence_unavailable")
    result: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("path"), str):
            raise RouteError("signature_evidence_unavailable")
        key = os.path.normcase(row["path"])
        if key not in unique or key in result:
            raise RouteError("signature_evidence_unavailable")
        if trust_identity(unique[key]) != identities[key]:
            raise RouteError("binary_changed_during_read")
        status = row.get("status")
        value: dict[str, Any] = {
            "path": key,
            "identity": identities[key],
            "status": status,
            "kind": row.get("kind"),
            "checked_at": time.time(),
        }
        if status == "Valid":
            der = row.get("subject_der")
            if not isinstance(der, str):
                raise RouteError("signature_evidence_unavailable")
            try:
                value.update(subject_names(base64.b64decode(der, validate=True)))
            except ValueError, UnicodeError:
                raise RouteError("certificate_subject_unverified") from None
            value["thumbprint"] = row.get("thumbprint")
            value["sha256"] = file_digest(unique[key])
        result[key] = value
    return result


def trusted_publisher(fact: dict[str, Any], endpoint: str) -> bool:
    expected = PUBLISHERS.get(endpoint)
    return bool(
        expected
        and fact.get("status") == "Valid"
        and fact.get("kind") == "Authenticode"
        and str(fact.get("organization", "")).casefold() == expected.casefold()
        and str(fact.get("common_name", "")).casefold() == expected.casefold()
    )
