"""Current-user Task Scheduler operations. No credentials, elevation or shell interpolation."""

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from agent_context_hub.domain.errors import HubError
from agent_context_hub.domain.message_routes import RouteError

TASK_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$p = [Console]::In.ReadToEnd() | ConvertFrom-Json
$s = New-Object -ComObject 'Schedule.Service'
$s.Connect()
$folder = $s.GetFolder('\')
$task = $null
foreach ($item in $folder.GetTasks(1)) { if ($item.Name -ceq $p.name) { $task = $item; break } }
if ($p.action -eq 'query') {
  if ($null -eq $task) { @{exists=$false} | ConvertTo-Json -Compress; exit }
  @{exists=$true; xml=$task.Xml; state=[int]$task.State;
    last_result=[int]$task.LastTaskResult} | ConvertTo-Json -Compress
  exit
}
if ($p.action -eq 'register') {
  if ($null -ne $task) { throw 'task_already_exists' }
  $null = $folder.RegisterTask($p.name, $p.xml, 2, $null, $null, 3, $null)
} else {
  if ($null -eq $task) { throw 'task_missing' }
  $algorithm = [Security.Cryptography.SHA256]::Create()
  $digest = $algorithm.ComputeHash([Text.Encoding]::UTF8.GetBytes($task.Xml))
  $hash = ([BitConverter]::ToString($digest)).Replace('-','').ToLowerInvariant()
  if ($hash -cne $p.expected) { throw 'task_definition_changed' }
  if ($p.action -eq 'start') { $null = $task.Run($null) }
  elseif ($p.action -eq 'stop') { $task.Stop(0) }
  elseif ($p.action -eq 'delete') { $folder.DeleteTask($p.name, 0) }
  elseif ($p.action -eq 'replace') {
    $null = $folder.RegisterTask($p.name, $p.xml, 6, $null, $null, 3, $null)
  }
  else { throw 'unsupported_task_action' }
}
@{state='done'} | ConvertTo-Json -Compress
"""


def powershell_json(script: str, data: dict[str, Any]) -> dict[str, Any]:
    if os.name != "nt":
        raise RouteError("unsupported_platform")
    result = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "[Console]::InputEncoding = [Text.UTF8Encoding]::new(); "
            "[Console]::OutputEncoding = [Text.UTF8Encoding]::new(); " + script,
        ],
        input=json.dumps(data, ensure_ascii=False),
        capture_output=True,
        encoding="utf-8",
        timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if result.returncode:
        raise RouteError("scheduled_task_operation_failed")
    value = json.loads(result.stdout.strip().lstrip("\ufeff"))
    if not isinstance(value, dict):
        raise RouteError("scheduled_task_response_invalid")
    return value


def user_sid() -> str:
    value = powershell_json(
        "@{sid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value} "
        "| ConvertTo-Json -Compress",
        {},
    ).get("sid")
    if not isinstance(value, str) or not value.startswith("S-1-"):
        raise RouteError("user_identity_unverified")
    return value


def task_name(store: Path) -> str:
    key = hashlib.sha256(os.path.normcase(str(store)).encode()).hexdigest()[:12]
    return "Agent Context Hub B-" + key


def service_xml(store: Path, prefix: list[str], sid: str, *, enabled: bool = True) -> str:
    ns = "http://schemas.microsoft.com/windows/2004/02/mit/task"
    ET.register_namespace("", ns)
    root = ET.Element("{" + ns + "}Task", {"version": "1.4"})

    def node(parent: ET.Element, tag: str, text: str | None = None, **attrs: str) -> ET.Element:
        value = ET.SubElement(parent, "{" + ns + "}" + tag, attrs)
        value.text = text
        return value

    node(node(root, "RegistrationInfo"), "Description", "agent-context-hub:" + str(store))
    trigger = node(node(root, "Triggers"), "LogonTrigger")
    node(trigger, "Enabled", str(enabled).lower())
    node(trigger, "UserId", sid)
    principal = node(node(root, "Principals"), "Principal", id="Owner")
    node(principal, "UserId", sid)
    node(principal, "LogonType", "InteractiveToken")
    node(principal, "RunLevel", "LeastPrivilege")
    settings = node(root, "Settings")
    for key, value in (
        ("MultipleInstancesPolicy", "IgnoreNew"),
        ("DisallowStartIfOnBatteries", "false"),
        ("StopIfGoingOnBatteries", "false"),
        ("StartWhenAvailable", "true"),
        ("RunOnlyIfNetworkAvailable", "false"),
        ("AllowStartOnDemand", "true"),
        ("Enabled", str(enabled).lower()),
        ("Hidden", "true"),
        ("RunOnlyIfIdle", "false"),
        ("ExecutionTimeLimit", "PT0S"),
    ):
        node(settings, key, value)
    restart = node(settings, "RestartOnFailure")
    node(restart, "Interval", "PT1M")
    node(restart, "Count", "3")
    action = node(node(root, "Actions", Context="Owner"), "Exec")
    pythonw = Path(prefix[0]).with_name("pythonw.exe")
    if not pythonw.is_file():
        raise RouteError("service_interpreter_missing")
    node(action, "Command", str(pythonw))
    node(
        action,
        "Arguments",
        subprocess.list2cmdline(
            [
                *prefix[1:],
                "--store",
                str(store),
                "--config",
                str(store / "config.json"),
                "b",
                "service",
                "run",
            ]
        ),
    )
    node(action, "WorkingDirectory", str(store))
    return ET.tostring(root, encoding="unicode")


class WindowsTasks:
    def query(self, name: str) -> dict[str, Any]:
        value = powershell_json(TASK_SCRIPT, {"action": "query", "name": name})
        if value.get("exists"):
            value["sha256"] = hashlib.sha256(value["xml"].encode("utf-8")).hexdigest()
        return value

    def change(
        self, action: str, name: str, *, xml: str = "", expected: str = ""
    ) -> dict[str, Any]:
        return powershell_json(
            TASK_SCRIPT, {"action": action, "name": name, "xml": xml, "expected": expected}
        )


def same_task(actual: str, expected: str) -> bool:
    """Accept Scheduler-added defaults only; all requested triggers/actions/policy must match."""
    try:
        a, b = ET.fromstring(actual), ET.fromstring(expected)
        ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
        for section in ("Triggers", "Actions", "Principals"):
            left, right = a.find("t:" + section, ns), b.find("t:" + section, ns)
            if left is None or right is None or len(left) != len(right):
                return False

        def match(left: ET.Element, right: ET.Element) -> bool:
            if left.tag != right.tag:
                return False
            if right.text and right.text.strip() != (left.text or "").strip():
                return False
            if any(left.attrib.get(k) != v for k, v in right.attrib.items()):
                return False
            for child in right:
                options = left.findall(child.tag)
                if len(options) != 1 or not match(options[0], child):
                    return False
            return True

        return match(a, b)
    except ET.ParseError:
        return False


SCHEDULER_PARENT_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$p = [Console]::In.ReadToEnd() | ConvertFrom-Json
$parentId = [uint32]$p.parent_pid
$service = Get-CimInstance Win32_Service -Filter "Name = 'Schedule'"
$process = Get-CimInstance Win32_Process -Filter ('ProcessId = ' + $parentId)
if ($null -eq $service -or $null -eq $process) { throw 'parent_unavailable' }
@{service_name=[string]$service.Name; service_pid=[int]$service.ProcessId;
  service_state=[string]$service.State; service_path=[string]$service.PathName;
  process_pid=[int]$process.ProcessId; process_name=[string]$process.Name;
  started_at=$process.CreationDate.ToFileTimeUtc()} | ConvertTo-Json -Compress
"""


def scheduler_service_parent(
    evidence: dict[str, Any], parent_pid: int, own_started_at: int, system: Path
) -> tuple[Path, int]:
    """Only the SCM's running Schedule process can substitute for a protected parent handle."""
    started = evidence.get("started_at")
    command = evidence.get("service_path", "")
    match = re.match(r'(?i)(?:"([^\"]+\.exe)"|(\S+\.exe))(?:\s|$)', str(command))
    image = Path(match.group(1) or match.group(2)) if match else None
    if (
        evidence.get("service_name") != "Schedule"
        or evidence.get("service_state") != "Running"
        or evidence.get("service_pid") != parent_pid
        or evidence.get("process_pid") != parent_pid
        or str(evidence.get("process_name")).casefold() != "svchost.exe"
        or type(started) is not int
        or not 0 < started <= own_started_at
        or image is None
        or image.resolve() != (system / "svchost.exe").resolve()
    ):
        raise RouteError("service_origin_unverified")
    return image, started


def scheduler_origin() -> dict[str, object]:
    from .codex_host import image_path
    from .windows_process import process_info

    if os.name != "nt":
        raise RouteError("service_origin_unverified")
    own = process_info(os.getpid())
    parent_pid = os.getppid()
    system = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    source = "process_handle"
    try:
        parent = Path(image_path(parent_pid))
        ancestor_started = process_info(parent_pid).started_at
    except RouteError, HubError:
        # Protected system svchost may deny OpenProcess even QUERY_LIMITED_INFORMATION.
        # Do not elevate or accept its name alone: pin the actual running Schedule service.
        evidence = powershell_json(SCHEDULER_PARENT_SCRIPT, {"parent_pid": parent_pid})
        parent, ancestor_started = scheduler_service_parent(
            evidence, parent_pid, own.started_at, system
        )
        source = "schedule_service_cim"
    if parent.parent.resolve() != system.resolve() or parent.name.casefold() not in (
        "svchost.exe",
        "taskeng.exe",
        "taskhostw.exe",
    ):
        raise RouteError("service_origin_unverified")
    if ancestor_started > own.started_at or os.getppid() != parent_pid:
        raise RouteError("service_origin_unverified")
    return {
        "pid": own.pid,
        "started_at": own.started_at,
        "parent_pid": parent_pid,
        "parent_started_at": ancestor_started,
        "parent_image": str(parent),
        "parent_evidence": source,
        "interpreter": sys.executable,
    }
