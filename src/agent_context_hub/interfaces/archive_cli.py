import argparse
import json
from urllib.parse import urlencode, urlsplit
from uuid import UUID

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.infrastructure.runtime.client import Connection, call


def dispatch(target: Connection, args: argparse.Namespace) -> object:
    try:
        if args.command in ("list-sessions", "list_sessions"):
            return call(
                target,
                "/v1/archive/sessions?" + urlencode({"roots": args.source}, doseq=True),
                timeout=60,
            )
        if args.command == "archive":
            return call(
                target,
                "/v1/archive/select",
                post=True,
                payload={"path": str(args.path.resolve())},
                timeout=60,
            )
        if args.command == "archives":
            return call(target, "/v1/archive/selected")
        if args.command == "refresh":
            return call(target, "/v1/archive/refresh", post=True, timeout=60)
        if args.command in ("gaps", "branches", "dependencies"):
            return call(
                target,
                f"/v1/archive/snapshots/{UUID(args.snapshot)}/{args.command}?"
                + urlencode({"start": args.start, "limit": args.limit}),
                timeout=60,
            )
        if args.command in ("show", "read-session", "read_session"):
            snapshot = str(UUID(args.snapshot))
            index = 0
            offset = 0
            if args.cursor:
                cursor = json.loads(args.cursor)
                if cursor["snapshot_id"] != snapshot or cursor["branch"] != args.branch:
                    raise ValueError("cursor_identity")
                index = cursor["next_index"]
                offset = cursor.get("byte_offset", 0)
            return call(
                target,
                "/v1/archive/browse",
                post=True,
                payload={
                    "snapshot_id": snapshot,
                    "branch": args.branch,
                    "next_index": index,
                    "byte_offset": offset,
                    "limit": args.limit,
                },
                timeout=60,
            )
        if args.command == "verify":
            return call(
                target,
                f"/v1/archive/snapshots/{UUID(args.snapshot)}/verify?"
                + urlencode({"check_source": "true" if args.source else "false"}),
                timeout=60,
            )
        pointer = urlsplit(args.pointer)
        snapshot = str(UUID(pointer.netloc))
        parts = pointer.path.strip("/").split("/")
        if (
            pointer.scheme != "ach"
            or pointer.query
            or pointer.fragment
            or len(parts) != 3
            or parts[0] not in ("records", "dependencies")
        ):
            raise ValueError("pointer")
        ordinal = int(parts[1])
        sha = parts[2]
        if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
            raise ValueError("hash")
        query = urlencode({"sha256": sha, "offset": args.offset, "limit": args.limit})
        return call(
            target, f"/v1/archive/snapshots/{snapshot}/{parts[0]}/{ordinal}?{query}", timeout=60
        )
    except (ValueError, KeyError, TypeError) as exc:
        raise HubError(ErrorCode.INVALID_INPUT) from exc
