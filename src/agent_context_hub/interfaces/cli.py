"""Agent Pigeon commands and compatibility aliases for existing installations."""

import sys

from .retired_entry import command_index, retired_hook

LIFECYCLE = frozenset(
    ("plan", "enable", "disable", "status", "check", "wake", "upgrade", "service")
)


def main() -> int:
    arguments = sys.argv[1:]
    if retired_hook(arguments):
        return 0  # Do not read stdin, load configuration, initialize a store, or contact a service.
    if "claude-wake-hook" in arguments:
        from .claude_wake_hook import main as wake_hook

        return wake_hook(arguments)
    if arguments == ["message-route-worker"]:
        from agent_context_hub.infrastructure.runtime.route_worker import main as worker

        return worker()
    return _main(arguments)


def _main(arguments: list[str]) -> int:
    import argparse
    from pathlib import Path
    from typing import get_args
    from urllib.parse import urlencode

    from agent_context_hub import __version__
    from agent_context_hub.domain.endpoints import EndpointCapability as Cap
    from agent_context_hub.domain.errors import ErrorCode, HubError
    from agent_context_hub.domain.message_routes import Endpoint, RouteError
    from agent_context_hub.endpoints.registry import builtins
    from agent_context_hub.infrastructure.runtime.config import load_settings
    from agent_context_hub.infrastructure.runtime.files import json_bytes
    from agent_context_hub.infrastructure.runtime.paths import StoreLayout

    parser = argparse.ArgumentParser(prog="agent-pigeon")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--store", type=Path)
    parser.add_argument("--config", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    from .b_cli import add_commands

    add_commands(commands)
    from .endpoint_cli import add_commands as add_endpoint

    registry = builtins()
    add_endpoint(commands, registry)
    from .history_cli import add_parser as add_history

    add_history(commands)

    commands.add_parser("antigravity-sidecar", help="由 Antigravity 桌面启动的接收进程")
    server = commands.add_parser("serve", help="启动本机服务")
    server.add_argument("--port", type=int)
    commands.add_parser("open", help="打开本机排查面板")
    commands.add_parser("stop", help="正常关闭本机服务")
    doctor = commands.add_parser("doctor", help="只读检查运行中服务")
    doctor.add_argument("--json", action="store_true")
    mcp = commands.add_parser("mcp", help="各客户端使用的标准输入输出 MCP")
    hosts = [n for n in registry.names(Cap.ORIGINATE_TASKS) if n in get_args(Endpoint)]
    mcp.add_argument("--messaging-endpoint", choices=hosts)
    inventory = commands.add_parser("inventory", help="只读列出本机传话目录")
    inventory.add_argument("--endpoint", choices=registry.names())
    inventory.add_argument("--purpose", choices=("send", "read"))
    inventory.add_argument("--query")
    inventory.add_argument("--cursor")
    inventory.add_argument("--limit", type=int, default=20)
    inventory.add_argument("--json", action="store_true")
    sources = commands.add_parser("sources", aliases=["archives"], help="列出全部已记录的原文来源")
    sources.add_argument("--cursor")
    sources.add_argument("--limit", type=int, default=20)
    sources.add_argument("--json", action="store_true")
    search = commands.add_parser("search", help="在固定快照中检索原文字串")
    search.add_argument("--source", required=True)
    search.add_argument("query")
    search.add_argument("--branch", default="all")
    search.add_argument("--cursor")
    search.add_argument("--limit", type=int, default=20)
    show = commands.add_parser(
        "show", aliases=["read-session", "read_session"], help="分页查看已有快照"
    )
    show.add_argument("snapshot")
    show.add_argument("--branch", default="all")
    show.add_argument("--cursor")
    show.add_argument("--limit", type=int, default=20)
    read = commands.add_parser("read", help="读取已有 ach:// 原文指针")
    read.add_argument("pointer")
    read.add_argument("--offset", type=int, default=0)
    read.add_argument("--limit", type=int, default=65536)
    verify = commands.add_parser("verify", help="只读核对已有归档")
    verify.add_argument("snapshot")
    verify.add_argument("--source", action="store_true")
    for name in ("gaps", "branches", "dependencies"):
        item = commands.add_parser(name, help="分页查看已有归档元数据")
        item.add_argument("snapshot")
        item.add_argument("--start", type=int, default=0)
        item.add_argument("--limit", type=int, default=20)

    # Old installed service arguments remain valid, but the legacy group is not advertised.
    values = list(arguments)
    index = command_index(values)
    if index < len(values) and values[index] == "b":
        if index + 1 < len(values) and values[index + 1] not in LIFECYCLE | {"--help", "-h"}:
            parser.error("旧兼容入口只接受安装、状态、服务和维护命令")
        values.pop(index)
    args = parser.parse_args(values)
    try:
        if args.command in LIFECYCLE:
            from .b_cli import dispatch as lifecycle_dispatch

            args.b_action = args.command
            return lifecycle_dispatch(args)
        if args.command == "endpoint":
            from agent_context_hub.bootstrap.runtime import application_root
            from agent_context_hub.infrastructure.runtime.client import Connection, connection

            from .endpoint_cli import dispatch as endpoint_dispatch

            def endpoint_connection() -> Connection:
                settings = load_settings(store=args.store, config=args.config)
                layout = StoreLayout.resolve(settings.store, application_root=application_root())
                return connection(layout)

            result_view = endpoint_dispatch(args, registry, endpoint_connection)
            sys.stdout.buffer.write(json_bytes(result_view))
            return 0
        settings = load_settings(store=args.store, config=args.config)
        from agent_context_hub.bootstrap.runtime import application_root

        layout = StoreLayout.resolve(settings.store, application_root=application_root())
        result: object
        if args.command == "history":
            from .history_cli import dispatch as history_dispatch

            result = history_dispatch(layout, args)
        elif args.command == "serve":
            import asyncio

            from agent_context_hub.bootstrap.runtime import serve

            if args.port is not None:
                settings = load_settings(store=args.store, config=args.config, port=args.port)
            asyncio.run(serve(settings))
            return 0
        elif args.command == "antigravity-sidecar":
            from .antigravity_sidecar import run as run_sidecar

            return run_sidecar(layout, settings.antigravity_sessions)
        elif args.command == "mcp":
            if args.messaging_endpoint is None:
                raise RouteError("retired_mcp_endpoint_use_messaging_endpoint")
            from .mcp import run

            return run(layout, messaging_endpoint=args.messaging_endpoint)
        else:
            from agent_context_hub.infrastructure.runtime.client import call, connection

            target = connection(layout)
            if args.command in ("sources", "archives"):
                if not 1 <= args.limit <= 100:
                    raise HubError(ErrorCode.INVALID_INPUT)
                query = {"limit": args.limit}
                if args.cursor is not None:
                    query["cursor"] = args.cursor
                result = call(target, "/v1/sources?" + urlencode(query))
            elif args.command == "inventory":
                if not 1 <= args.limit <= 50:
                    raise HubError(ErrorCode.INVALID_INPUT)
                query = {
                    k: getattr(args, k)
                    for k in ("endpoint", "purpose", "query", "cursor", "limit")
                    if getattr(args, k) is not None
                }
                result = call(target, "/v2/messaging/sessions?" + urlencode(query), timeout=60)
            elif args.command in (
                "search",
                "show",
                "read-session",
                "read_session",
                "read",
                "verify",
                "gaps",
                "branches",
                "dependencies",
            ):
                from .archive_cli import dispatch as archive_dispatch

                result = archive_dispatch(target, args)
            elif args.command == "open":
                import webbrowser

                call(target, "/v1/status")
                if not webbrowser.open(target.base_url + "/#session=" + target.token):
                    raise HubError(ErrorCode.SERVICE_UNAVAILABLE)
                result = {"opened": True}
            elif args.command == "stop":
                result = call(target, "/v1/shutdown", post=True)
            else:
                result = call(target, "/v1/status")
        sys.stdout.buffer.write(json_bytes(result))
        return 0
    except KeyboardInterrupt:
        return 130
    except RouteError as error:
        sys.stderr.buffer.write(json_bytes({"state": "blocked", "code": error.code}))
        return 1
    except HubError as error:
        sys.stderr.buffer.write(json_bytes({"code": error.code.value}))
        return 1
