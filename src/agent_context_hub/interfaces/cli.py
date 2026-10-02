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
        if args.command == "open":
            import webbrowser

            call(target, "/v1/status")
            if not webbrowser.open(target.base_url + "/#session=" + target.token):
                raise HubError(ErrorCode.SERVICE_UNAVAILABLE)
            result: object = {"opened": True}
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
