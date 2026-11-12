"""Public installation lifecycle commands; plan/check/status never enable or message a client."""

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any


def run_service(args: argparse.Namespace) -> int:
    import asyncio

    from agent_context_hub.infrastructure.runtime import b_lifecycle as life
    from agent_context_hub.infrastructure.runtime.config import load_settings
    from agent_context_hub.infrastructure.runtime.files import atomic_write, json_bytes
    from agent_context_hub.infrastructure.runtime.service_host import prepare

    layout = life.layout_for(args.store)
    try:
        prepare(layout)
        from agent_context_hub.bootstrap.runtime import serve

        asyncio.run(serve(load_settings(store=layout.root, config=args.config)))
        return 0
    except Exception as error:
        if layout.child("tmp").is_dir():
            atomic_write(
                layout,
                layout.child("b-service-error.json"),
                json_bytes(
                    {
                        "at": time.time(),
                        "code": getattr(error, "code", type(error).__name__),
                        "state": "failed",
                        "store": str(layout.root),
                    }
                ),
            )
        return 1


def add_commands(actions: Any) -> None:
    for name in ("plan", "enable"):
        child = actions.add_parser(name)
        child.add_argument("--project", type=Path, default=Path.cwd())
        child.add_argument("--part", choices=("service", "codex", "claude"), default="service")
        child.add_argument("--claude-scope", choices=("user", "local"), default="user")
        child.add_argument("--notifications", choices=("on", "off"), default="on")
        child.add_argument("--server-name", choices=("agent_pigeon", "agent_context_hub_b"))
        child.add_argument(
            "--codex-cwd",
            choices=("code-root", "none"),
            help="仅 Codex：默认以代码根启动；none 不写 cwd，供受管回退使用。",
        )
        child.add_argument("--json", action="store_true")
        if name == "plan":
            child.add_argument("--out", type=Path)
        if name == "enable":
            child.add_argument("--apply", action="store_true")
            child.add_argument("--expect-plan", required=True)
    for name in ("status", "check"):
        child = actions.add_parser(name)
        child.add_argument("--json", action="store_true")
        child.add_argument("--project", type=Path)
    wake = actions.add_parser("wake", help="Claude 隐藏回复通知钩子的预览、安装和回退")
    wake_actions = wake.add_subparsers(dest="wake_action", required=True)
    for name in ("plan", "status", "enable", "disable"):
        child = wake_actions.add_parser(name)
        child.add_argument("--json", action="store_true")
        if name in ("plan", "status"):
            child.add_argument("--out", type=Path)
        if name in ("enable", "disable"):
            child.add_argument("--apply", action="store_true")
        if name == "enable":
            child.add_argument("--expect-plan", required=True)
    child = actions.add_parser("disable")
    child.add_argument("--project", type=Path, default=Path.cwd())
    child.add_argument("--part", choices=("service", "codex", "claude", "all"), required=True)
    child.add_argument("--apply", action="store_true")
    service = actions.add_parser("service")
    service.add_argument("service_action", choices=("start", "stop", "restart", "status", "run"))
    upgrade = actions.add_parser("upgrade")
    upgrade.add_argument("upgrade_action", choices=("inspect", "report", "apply"))
    upgrade.add_argument("--json", action="store_true")
    upgrade.add_argument("--review", type=Path)
    upgrade.add_argument("--expect-review")
    upgrade.add_argument("--apply", action="store_true")
    upgrade.add_argument("--out", type=Path)


def dispatch(args: argparse.Namespace) -> int:
    from agent_context_hub.domain.message_routes import RouteError
    from agent_context_hub.infrastructure.runtime import b_lifecycle as life
    from agent_context_hub.infrastructure.runtime.b_maintenance import disable, service_action

    if (
        args.b_action == "upgrade"
        and args.upgrade_action == "apply"
        and (getattr(args, "out", None) is not None)
    ):
        raise RouteError("output_only_for_inspection")
    layout = life.layout_for(args.store)
    if args.b_action == "service" and args.service_action == "run":
        return run_service(args)
    result: dict[str, Any]
    if args.b_action == "wake":
        from agent_context_hub.infrastructure.runtime import claude_wake_install as wake

        if args.wake_action == "plan":
            result = wake.plan(layout)
        elif args.wake_action == "status":
            result = wake.status(layout)
        elif not args.apply:
            raise RouteError("apply_flag_required")
        elif args.wake_action == "enable":
            result = wake.enable(layout, args.expect_plan)
        else:
            result = wake.disable(layout)
    elif args.b_action in ("plan", "enable"):
        try:
            value = (
                life.resume_or_plan(
                    layout,
                    args.project,
                    args.part,
                    args.claude_scope,
                    args.expect_plan,
                    notifications=args.notifications == "on",
                    server_name=args.server_name,
                    codex_cwd=args.codex_cwd,
                )
                if args.b_action == "enable"
                else life.plan(
                    layout,
                    args.project,
                    args.part,
                    args.claude_scope,
                    notifications=args.notifications == "on",
                    server_name=args.server_name,
                    codex_cwd=args.codex_cwd,
                )
            )
        except RouteError as error:
            if error.code != "name_migration_required_first":
                raise
            print(
                json.dumps(
                    {
                        "state": "blocked",
                        "code": error.code,
                        "next_steps": [
                            "旧名且无 cwd：先 --codex-cwd none 改名，再按默认 code-root 更新。",
                            "回退：保持名称以 --codex-cwd none 去掉 cwd，再改名。",
                        ],
                    },
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            return 2
        if args.b_action == "enable":
            if not args.apply:
                raise RouteError("apply_flag_required")
            result = life.apply_plan(layout, value, args.expect_plan)
        else:
            result = value
    elif args.b_action in ("status", "check"):
        result = life.status(layout)
        if args.b_action == "check":
            result["inspection"] = life.inspection(layout)
    elif args.b_action == "disable":
        if not args.apply:
            raise RouteError("apply_flag_required")
        result = disable(layout, args.project, args.part)
    elif args.b_action == "service":
        result = service_action(layout, args.service_action)
    elif args.b_action == "upgrade":
        if args.upgrade_action == "apply":
            if not args.apply or not args.review or (not args.expect_review):
                raise RouteError("review_and_apply_required")
            raw = args.review.read_bytes()
            result = life.apply_upgrade(layout, json.loads(raw), args.expect_review, raw)
        else:
            result = life.inspection(layout)
            if args.upgrade_action == "report":
                result = {
                    "state": "review_required",
                    "summary": "Agent Pigeon 升级适配请求："
                    + ", ".join(result["changes"])
                    + "。请核对两端版本和协议，版本差异经复查后更新资格；其他变化先向用户确认。",
                    "inspection": result,
                }
    else:
        raise RouteError("invalid_action")
    rendered = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    output = getattr(args, "out", None)
    if output is not None:
        with output.open("x", encoding="utf-8") as stream:
            stream.write(rendered)
    print(rendered, end="")
    return 0
