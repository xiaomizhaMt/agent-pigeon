import argparse

from agent_context_hub.infrastructure.runtime.client import Connection, call


def dispatch(target: Connection, args: argparse.Namespace) -> object:
    if args.command == "identity-request":
        return call(
            target,
            "/v1/sync/pairs/" + args.pair_id + "/identity-request",
            post=True,
            timeout=60,
            payload={"purpose": args.purpose},
        )
    if args.command == "identity-observe":
        import os

        from agent_context_hub.adapters.runtime_identity import collect_claude_identity

        return call(
            target,
            "/v1/sync/identity/" + args.probe_id + "/report",
            post=True,
            timeout=60,
            payload=collect_claude_identity(os.environ.get),
        )
    if args.command in ("pairs", "candidates"):
        return call(target, "/v1/sync/" + args.command, timeout=60)
    if args.command == "link":
        return call(
            target,
            "/v1/sync/link",
            post=True,
            timeout=60,
            payload={
                "left_snapshot": args.left_snapshot,
                "right_snapshot": args.right_snapshot,
                "left_branch": args.left_branch,
                "right_branch": args.right_branch,
            },
        )
    if args.command == "sync":
        return call(
            target,
            "/v1/sync/prepare",
            post=True,
            timeout=60,
            payload={"pair_id": args.pair_id, "side": args.to},
        )
    path = "/v1/sync/deliveries/" + args.delivery_id
    if args.command == "ack":
        return call(target, path + "/ack", post=True, timeout=60)
    if args.command == "offer-page":
        return call(
            target,
            path + "/offer-page",
            post=True,
            timeout=60,
            payload={
                "target_session": args.target_session,
                "start": args.start,
                "limit": args.limit,
            },
        )
    if args.command in ("read-delivery", "offer"):
        return call(
            target,
            path + ("/read" if args.command == "read-delivery" else "/offer"),
            post=True,
            timeout=60,
            payload={"target_session": args.target_session, "index": args.index},
        )
    return call(target, path)
