import argparse
import json
import sys
from pathlib import Path

from agent_context_hub import __version__
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.message_routes import RouteError
from agent_context_hub.infrastructure.runtime.config import Settings, load_settings
from agent_context_hub.infrastructure.runtime.files import json_bytes
from agent_context_hub.infrastructure.runtime.paths import StoreLayout


def main() -> int:
    if "claude-wake-hook" in sys.argv[1:]:
        from .claude_wake_hook import main as wake_hook

        return wake_hook(sys.argv[1:])
    if len(sys.argv) == 2 and sys.argv[1] == "message-route-worker":
        from agent_context_hub.infrastructure.runtime.route_worker import main as route_worker

        return route_worker()
    if "native-hook" in sys.argv[1:] and not any(
        option in sys.argv[1:] for option in ("--help", "-h", "--version")
    ):
        from .native_deadline import bounded_native_hook

        return bounded_native_hook(_main)
    return _main()


def _main() -> int:
    parser = argparse.ArgumentParser(prog="agent-context-hub")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--store", type=Path)
    parser.add_argument("--config", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    from .b_cli import add_parser as add_b_parser

    add_b_parser(commands)
    server = commands.add_parser("serve", help="启动本机服务；不安装客户端 hook")
    server.add_argument("--port", type=int)
    commands.add_parser("status", help="查看本地服务状态")
    commands.add_parser("requests", help="查看确认请求")
    commands.add_parser("open", help="打开本机确认面板")
    commands.add_parser("stop", help="正常关闭本地服务")
    mcp = commands.add_parser("mcp", help="标准输入输出 MCP；连接既有本机服务，不启动模型")
    mcp.add_argument(
        "--messaging-endpoint",
        choices=("codex", "claude"),
        help="加载 B 工具；项目安装即允许互发，原生路线须通过版本和能力核验",
    )
    commands.add_parser("inventory", help="显式读取两端本机会话元数据清单；不选择归档")
    commands.add_parser("drafts", help="离线列出被拦草稿；不输出正文")
    draft = commands.add_parser("draft", help="离线取回一条草稿原话；不会自动重发")
    draft.add_argument("draft_id")
    for name in ("pause", "resume"):
        control = commands.add_parser(name, help="离线暂停／恢复本项目桥接；不改变接收水位")
        pause_target = control.add_mutually_exclusive_group(required=True)
        pause_target.add_argument("--project", type=Path)
        pause_target.add_argument("--scope", help="只暂停／恢复这个已配置的原生入口")
    plugin = commands.add_parser("plugin", help="预览、生成和移除仅由本工具拥有的插件包")
    actions = plugin.add_subparsers(dest="action", required=True)
    preview = actions.add_parser("preview", help="仅预览文件和哈希；不安装到客户端")
    preview.add_argument("--endpoint", choices=("codex", "claude"), required=True)
    preview.add_argument("--destination", type=Path, required=True)
    launcher = preview.add_mutually_exclusive_group(required=True)
    launcher.add_argument("--python", type=Path)
    launcher.add_argument("--core", type=Path)
    preview.add_argument("--entry", type=Path)
    preview.add_argument("--out", type=Path, help="另存 UTF-8 审阅计划；目标必须不存在")
    preview.add_argument("--service-config", type=Path, help="插件使用的本机服务配置")
    preview.add_argument("--native-scope", help="同时包装配置中明确启用的原生入口；仍需客户端信任")
    preview.add_argument(
        "--messaging", action="store_true", help="仅预览 B MCP 工具包；不启用 A hook 或安装配置"
    )
    apply = actions.add_parser("apply", help="按已审阅计划的哈希生成新插件目录")
    apply.add_argument("--plan", type=Path, required=True)
    apply.add_argument("--sha256", required=True)
    remove_preview = actions.add_parser("remove-preview")
    remove_preview.add_argument("--destination", type=Path, required=True)
    remove = actions.add_parser("remove")
    remove.add_argument("--destination", type=Path, required=True)
    remove.add_argument("--sha256", required=True)
    doctor = commands.add_parser("doctor", help="检查本地服务")
    doctor.add_argument("--request-confirmation", action="store_true", help="提交合成确认流程检查")
    hook = commands.add_parser("hook", help="规范化事件入口；真实客户端接入尚未启用")
    hook.add_argument("--project", type=Path, required=True)
    hook.add_argument("--enabled-scope", action="store_true")
    native_hook = commands.add_parser("native-hook", help="已配置范围的原生 UserPromptSubmit 入口")
    native_hook.add_argument("--scope", required=True)
    sessions = commands.add_parser(
        "list-sessions", aliases=["list_sessions"], help="只读发现会话；不自动归档"
    )
    sessions.add_argument("--source", action="append", default=[])
    archive = commands.add_parser("archive", help="选择并完整归档一个源文件，随后持续采集")
    archive.add_argument("path", type=Path)
    archive_key = commands.add_parser(
        "archive-source", help="按刚发现的来源标识归档，不输出私有路径"
    )
    archive_key.add_argument("source_key")
    commands.add_parser("archives", aliases=["sources"], help="查看已选来源、最新快照及采集错误")
    commands.add_parser("refresh", aliases=["scan"], help="补采已选择来源，不触发同步")
    search = commands.add_parser("search", help="在固定归档中按原文字串检索；不经过摘要")
    search.add_argument("query")
    search.add_argument("--source", required=True, help="固定快照 ID")
    search.add_argument("--branch", default="all")
    search.add_argument("--cursor", help="上次返回的 next_cursor JSON")
    search.add_argument("--limit", type=int, default=20)
    pack = commands.add_parser("pack", help="原文目录、既有提炼及未引用区间；不生成摘要")
    pack.add_argument("snapshot")
    pack.add_argument("--branch", default="all")
    pack.add_argument("--notes", type=Path, help="带原文指针的既有提炼 JSON 文件")
    pack.add_argument("--start", type=int, default=0)
    pack.add_argument("--limit", type=int, default=20)
    verify_pack = commands.add_parser("verify-pack", help="核对上下文包指针、目录和覆盖声明")
    verify_pack.add_argument("path", type=Path)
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
        if args.command == "b":
            from .b_cli import dispatch as dispatch_b

            return dispatch_b(args)
        package_file = Path(__file__).resolve()
        app_root = (
            package_file.parents[3] if package_file.parents[2].name == "src" else Path(sys.prefix)
        )
        layout = None
        if args.store is not None and args.command in ("hook", "native-hook"):
            from agent_context_hub.infrastructure.runtime.offline import is_paused, is_scope_paused

            layout = StoreLayout.resolve(args.store, application_root=app_root)
            if (
                args.command == "native-hook"
                and is_scope_paused(layout, args.scope)
                or args.command == "hook"
                and is_paused(layout, args.project)
            ):
                return 0
        settings = (
            Settings(args.store)
            if args.store is not None and args.command in ("pause", "resume", "drafts", "draft")
            else load_settings(
                store=args.store, config=args.config, port=getattr(args, "port", None)
            )
        )
        if layout is None:
            layout = StoreLayout.resolve(settings.store, application_root=app_root)
        if args.command == "serve":
            import asyncio

            from agent_context_hub.bootstrap.runtime import serve

            asyncio.run(serve(settings))
            return 0
        if args.command == "hook":
            from .hook import run

            return run(layout, args.project, enabled_scope=args.enabled_scope)
        if args.command == "native-hook":
            from .native_hook import run as native_run

            return native_run(settings, layout, args.scope)
        if args.command == "mcp":
            from agent_context_hub.infrastructure.runtime.message_acceptance import load_acceptance

            from .mcp import run as run_mcp

            acceptance = (
                load_acceptance(
                    settings.messaging_manifest, settings.messaging_sha256 or "", layout
                )
                if settings.messaging_manifest is not None
                else None
            )
            return run_mcp(
                layout, messaging_endpoint=args.messaging_endpoint, acceptance=acceptance
            )
        if args.command in ("drafts", "draft", "pause", "resume", "plugin"):
            from .local_cli import dispatch as local_dispatch

            sys.stdout.buffer.write(json_bytes(local_dispatch(layout, args)))
            return 0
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
            "archive-source",
            "archives",
            "sources",
            "refresh",
            "scan",
            "search",
            "pack",
            "verify-pack",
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
        elif args.command == "inventory":
            result = call(target, "/v1/inventory/refresh", post=True, timeout=60)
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
    except RouteError as exc:
        sys.stderr.buffer.write(json_bytes({"state": "blocked", "code": exc.code}))
        return 1
    except HubError as exc:
        if args.command in ("hook", "native-hook"):
            if args.command == "native-hook" or args.enabled_scope:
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
        if args.command in ("hook", "native-hook"):
            if args.command == "native-hook" or args.enabled_scope:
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
