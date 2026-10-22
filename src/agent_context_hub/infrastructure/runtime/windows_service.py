"""Current-user Task Scheduler operations. No credentials, elevation or shell interpolation."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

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


def scheduler_origin() -> dict[str, object]:
    from .codex_host import image_path
    from .windows_process import process_info

    if os.name != "nt":
        raise RouteError("service_origin_unverified")
    parent = Path(image_path(os.getppid()))
    system = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    if parent.parent.resolve() != system.resolve() or parent.name.casefold() not in (
        "svchost.exe",
        "taskeng.exe",
        "taskhostw.exe",
    ):
        raise RouteError("service_origin_unverified")
    own, ancestor = process_info(os.getpid()), process_info(os.getppid())
    if ancestor.started_at > own.started_at:
        raise RouteError("service_origin_unverified")
    return {
        "pid": own.pid,
        "started_at": own.started_at,
        "parent_pid": ancestor.pid,
        "parent_image": str(parent),
        "interpreter": sys.executable,
    }
