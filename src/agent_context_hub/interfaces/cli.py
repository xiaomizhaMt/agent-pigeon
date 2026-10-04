import argparse
import json
import sys
from pathlib import Path

from agent_context_hub import __version__
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.infrastructure.runtime.config import load_settings
from agent_context_hub.infrastructure.runtime.files import json_bytes
from agent_context_hub.infrastructure.runtime.paths import StoreLayout


def main() -> int:
    parser = argparse.ArgumentParser(prog="agent-context-hub")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--store", type=Path)
    parser.add_argument("--config", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    server = commands.add_parser("serve", help="启动本机服务；不安装客户端 hook")
    server.add_argument("--port", type=int)
    commands.add_parser("status", help="查看本地服务状态")
    commands.add_parser("requests", help="查看确认请求")
    commands.add_parser("open", help="打开本机确认面板")
    commands.add_parser("stop", help="正常关闭本地服务")
    doctor = commands.add_parser("doctor", help="检查本地服务")
    doctor.add_argument("--request-confirmation", action="store_true", help="提交合成确认流程检查")
    hook = commands.add_parser("hook", help="规范化事件入口；真实客户端接入尚未启用")
    hook.add_argument("--project", type=Path, required=True)
    hook.add_argument("--enabled-scope", action="store_true")
    sessions = commands.add_parser(
        "list-sessions", aliases=["list_sessions"], help="只读发现会话；不自动归档"
    )
    sessions.add_argument("--source", action="append", default=[])
    archive = commands.add_parser("archive", help="选择并完整归档一个源文件，随后持续采集")
    archive.add_argument("path", type=Path)
    commands.add_parser("archives", help="查看已选来源、最新快照及采集错误")
    commands.add_parser("refresh", help="补采已选择来源，不触发同步")
    show = commands.add_parser(
        "show", aliases=["read-session", "read_session"], help="按固定快照分页列出原文指针"
    )
    show.add_argument("snapshot")
    show.add_argument("--branch", default="all")
    show.add_argument("--cursor", help="上次返回的完整 next_cursor JSON")
    show.add_argument("--limit", type=int, default=20)
    read = commands.add_parser("read", help="读取 ach:// 原文指针；返回精确字节页")
    read.add_argument("pointer")
    read.add_argument("--offset", type=int, default=0)
    read.add_argument("--limit", type=int, default=65536)
    verify = commands.add_parser("verify", help="校验已入账归档，不推进同步位置")
    verify.add_argument("snapshot")
    verify.add_argument("--source", action="store_true", help="另外核对源文件是否增长或变化")
    for name, help_text in (
        ("gaps", "分页查看快照缺口"),
        ("branches", "分页查看快照分支"),
        ("dependencies", "分页查看快照外置依赖"),
    ):
        metadata = commands.add_parser(name, help=help_text)
        metadata.add_argument("snapshot")
        metadata.add_argument("--start", type=int, default=0)
        metadata.add_argument("--limit", type=int, default=20)
    commands.add_parser("pairs", help="查看已提交的配对请求与正文覆盖；不自动配对")
    commands.add_parser("candidates", help="在已选归档中按客户端项目归属列出同名候选")
    link = commands.add_parser("link", help="提出配对；必须到面板确认范围")
    link.add_argument("left_snapshot")
    link.add_argument("right_snapshot")
    link.add_argument("--left-branch")
    link.add_argument("--right-branch")
    sync = commands.add_parser("sync", help="准备或返回固定批次，不主动启动目标")
    sync.add_argument("pair_id")
    sync.add_argument("--to", choices=("left", "right"), required=True)
    for name in ("delivery", "read-delivery", "offer", "offer-page", "ack"):
        command = commands.add_parser(name, help="查看批次／显式读取／核对原生接收证据")
        command.add_argument("delivery_id")
        if name in ("read-delivery", "offer"):
            command.add_argument("--index", type=int, required=True)
        if name in ("read-delivery", "offer", "offer-page"):
            command.add_argument("--target-session", required=True)
        if name == "offer-page":
            command.add_argument("--start", type=int, default=0)
            command.add_argument("--limit", type=int, default=16)
    request_identity = commands.add_parser(
        "identity-request", help="生成仅用于下一次操作的 Claude 身份采集请求"
    )
    request_identity.add_argument("pair_id")
    request_identity.add_argument("--purpose", choices=("bind", "prepare", "ack"), required=True)
    observe_identity = commands.add_parser(
        "identity-observe", help="仅在 Claude 工具子进程中读取两个白名单会话变量"
    )
    observe_identity.add_argument("probe_id")
    args = parser.parse_args()
    try:
        settings = load_settings(
            store=args.store, config=args.config, port=getattr(args, "port", None)
        )
        package_file = Path(__file__).resolve()
        app_root = (
            package_file.parents[3] if package_file.parents[2].name == "src" else Path(sys.prefix)
        )
        layout = StoreLayout.resolve(settings.store, application_root=app_root)
        if args.command == "serve":
            import asyncio

            from agent_context_hub.bootstrap.runtime import serve

            asyncio.run(serve(settings))
            return 0
        if args.command == "hook":
            from .hook import run

            return run(layout, args.project, enabled_scope=args.enabled_scope)
        from agent_context_hub.infrastructure.runtime.client import call, connection

        target = connection(layout)
        result: object
        if args.command in (
            "pairs",
            "candidates",
            "link",
            "sync",
            "delivery",
            "read-delivery",
            "offer",
            "offer-page",
            "ack",
            "identity-request",
            "identity-observe",
        ):
            from .sync_cli import dispatch as sync_dispatch

            result = sync_dispatch(target, args)
        elif args.command in (
            "list-sessions",
            "list_sessions",
            "archive",
            "archives",
            "refresh",
            "show",
            "read-session",
            "read_session",
            "read",
            "verify",
            "gaps",
            "branches",
            "dependencies",
        ):
            from .archive_cli import dispatch

            result = dispatch(target, args)
        elif args.command == "open":
            import webbrowser

            call(target, "/v1/status")
            if not webbrowser.open(target.base_url + "/#session=" + target.token):
                raise HubError(ErrorCode.SERVICE_UNAVAILABLE)
            result = {"opened": True}
        elif args.command == "requests":
            result = call(target, "/v1/requests")
        elif args.command == "doctor" and args.request_confirmation:
            result = call(target, "/v1/diagnostic-request", post=True)
        elif args.command == "stop":
            result = call(target, "/v1/shutdown", post=True)
        else:
            result = call(target, "/v1/status")
        sys.stdout.buffer.write(json_bytes(result))
        return 0
    except KeyboardInterrupt:
        return 130
    except HubError as exc:
        if args.command == "hook":
            if args.enabled_scope:
                sys.stdout.buffer.write(
                    json_bytes(
                        {
                            "decision": "block",
                            "reason": "无法读取服务配置。原文未保存，请保留输入。",
                        }
                    )
                )
            return 0
        details = {"code": exc.code.value}
        if exc.code == ErrorCode.STORE_IN_GIT:
            details["message"] = "数据目录位于 Git 工作目录内，请通过 --store 选择仓库外的位置。"
        sys.stderr.buffer.write(json_bytes(details))
        return 1
    except OSError, json.JSONDecodeError:
        if args.command == "hook":
            if args.enabled_scope:
                sys.stdout.buffer.write(
                    json_bytes(
                        {
                            "decision": "block",
                            "reason": "无法读取上下文状态。原文未保存，请保留输入。",
                        }
                    )
                )
            return 0
        sys.stderr.buffer.write(json_bytes({"code": ErrorCode.SERVICE_UNAVAILABLE.value}))
        return 1
