"""Explicit offline history inspection. No service startup and no migration."""

import argparse
from typing import Any

from agent_context_hub.infrastructure.runtime.paths import StoreLayout
from agent_context_hub.infrastructure.storage.history import HistoryReader


def add_parser(commands: Any) -> None:
    parser = commands.add_parser("history", help="只读列出或分页导出历史数据")
    actions = parser.add_subparsers(dest="history_action", required=True)
    tables = actions.add_parser("tables")
    tables.add_argument("--json", action="store_true")
    export = actions.add_parser("export")
    export.add_argument("--table", required=True)
    export.add_argument("--cursor")
    export.add_argument("--limit", type=int, default=20)
    export.add_argument("--max-bytes", type=int, default=65536)
    export.add_argument("--json", action="store_true")


def dispatch(layout: StoreLayout, args: argparse.Namespace) -> dict[str, object]:
    reader = HistoryReader(layout.child("state.sqlite"))
    if args.history_action == "tables":
        return reader.tables()
    return reader.export(args.table, cursor=args.cursor, limit=args.limit, max_bytes=args.max_bytes)
