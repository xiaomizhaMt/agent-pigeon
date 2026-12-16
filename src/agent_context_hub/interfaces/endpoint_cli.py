"""Read-only endpoint self-checks and registry discovery."""

import argparse
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlencode

from agent_context_hub.domain.endpoints import EndpointCapability as Cap
from agent_context_hub.domain.endpoints import EndpointDescription
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.message_routes import RouteError
from agent_context_hub.endpoints.registry import EndpointRegistry
from agent_context_hub.endpoints.sample import inspect_sample
from agent_context_hub.infrastructure.runtime.client import Connection, call


def add_commands(
    commands: argparse._SubParsersAction[argparse.ArgumentParser], registry: EndpointRegistry
) -> None:
    group = commands.add_parser("endpoint", help="列出已登记的端，检查能力或来源统计")
    actions = group.add_subparsers(dest="endpoint_action", required=True)
    listing = actions.add_parser("list", help="列出已登记的端及声明的能力")
    checking = actions.add_parser("check", help="核对能力声明和可用的运行证据")
    checking.add_argument("name", choices=registry.names())
    inspect = actions.add_parser("inspect", help="只读统计一个来源的记录和覆盖范围")
    inspect.add_argument("name", nargs="?", choices=registry.names(Cap.CONTEXT_READ))
    selector = inspect.add_mutually_exclusive_group(required=True)
    selector.add_argument("--source", metavar="ID", help="登记来源的稳定 ID")
    selector.add_argument("--sample", type=Path, metavar="FILE", help="人工编写的固定格式样例")
    selector.add_argument("--snapshot", metavar="ID", help="已经保存的快照")
    for action in (listing, checking, inspect):
        action.add_argument("--json", action="store_true", help="输出 JSON")


def _mapping(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


def _check(
    cap: Cap, description: EndpointDescription, status: dict[str, object], unavailable: str | None
) -> tuple[str, str]:
    if not description.supports(cap):
        return "not_declared", "not_declared"
    if unavailable is not None:
        return "unverified", unavailable
    upgrade = _mapping(status.get("upgrade"))
    endpoint = _mapping(_mapping(upgrade.get("endpoints")).get(description.name))
    if cap == Cap.MANAGED_INSTALL:
        installed = _mapping(_mapping(status.get("installation")).get("parts")).get(
            description.name
        )
        if type(installed) is bool:
            return (
                ("passed", "client_entry_installed") if installed else ("failed", "not_installed")
            )
    role = {Cap.ORIGINATE_TASKS: "identity", Cap.ACCEPT_TASKS: "receive", Cap.WAKE: "wake"}.get(cap)
    if role is not None:
        if upgrade.get("sending_paused") is True:
            return "failed", str(upgrade.get("reason") or "sending_paused")
        if endpoint.get(role) == "ready":
            return "passed", "qualified_" + role
        if endpoint.get(role) in ("waiting", "unavailable"):
            return "unverified", str(endpoint.get("reason") or endpoint[role])
        if endpoint.get(role) == "maintenance":
            return "failed", str(endpoint.get("reason") or "maintenance")
    if cap == Cap.COMPATIBILITY and endpoint:
        if "maintenance" in (endpoint.get(k) for k in ("identity", "receive", "wake")):
            return "failed", str(endpoint.get("reason") or "maintenance")
        if upgrade.get("state") == "ready" and endpoint.get("identity") == "ready":
            return "passed", "active_qualification"
    if cap == Cap.CONTEXT_READ:
        return "unverified", "source_not_selected"
    return "unverified", "no_runtime_evidence"


def dispatch(
    args: argparse.Namespace, registry: EndpointRegistry, connection: Callable[[], Connection]
) -> dict[str, object]:
    if args.endpoint_action == "list":
        return {"endpoints": registry.catalog()}
    if args.endpoint_action == "inspect" and args.sample is not None:
        if args.name is not None:
            raise HubError(ErrorCode.INVALID_INPUT)
        return inspect_sample(args.sample)
    if args.endpoint_action == "inspect" and args.snapshot is not None:
        if args.name is not None:
            raise HubError(ErrorCode.INVALID_INPUT)
        value = call(
            connection(),
            "/v2/messaging/source-inspection?" + urlencode({"snapshot_id": args.snapshot}),
            timeout=20,
        )
        if not isinstance(value, dict):
            raise HubError(ErrorCode.SERVICE_UNAVAILABLE)
        return value
    entry = registry.find(args.name) if args.name else None
    if entry is None:
        raise HubError(ErrorCode.INVALID_INPUT)
    description = entry.description
    if args.endpoint_action == "inspect":
        if not args.source or not description.supports(Cap.CONTEXT_READ):
            raise HubError(ErrorCode.INVALID_INPUT)
        value = call(
            connection(),
            "/v2/messaging/source-inspection?"
            + urlencode({"endpoint": args.name, "source_id": args.source}),
            timeout=20,
        )
        if not isinstance(value, dict):
            raise HubError(ErrorCode.SERVICE_UNAVAILABLE)
        return value
    unavailable = None
    try:
        status = _mapping(call(connection(), "/v2/messaging/status"))
    except HubError as exc:
        if exc.code != ErrorCode.SERVICE_UNAVAILABLE:
            raise
        unavailable, status = exc.code.value, {}
    except RouteError as exc:
        if exc.code != "service_unavailable":
            raise
        unavailable, status = exc.code, {}
    checks = []
    for capability in Cap:
        result, reason = _check(capability, description, status, unavailable)
        checks.append(
            {
                "capability": capability.value,
                "declared": description.supports(capability),
                "result": result,
                "reason": reason,
            }
        )
    report: dict[str, object] = {"endpoint": description.name, "checks": checks}
    scope = _mapping(status.get("session_scope")).get(description.name)
    if isinstance(scope, dict):
        report["session_scope"] = scope
    return report
