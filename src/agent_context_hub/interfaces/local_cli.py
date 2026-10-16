import argparse
import json

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.infrastructure.runtime.files import json_bytes
from agent_context_hub.infrastructure.runtime.offline import (
    draft,
    drafts,
    set_paused,
    set_scope_paused,
)
from agent_context_hub.infrastructure.runtime.paths import StoreLayout
from agent_context_hub.infrastructure.runtime.plugin_bundle import (
    apply,
    plan_hash,
    preview,
    removal_preview,
    remove,
)


def dispatch(layout: StoreLayout, args: argparse.Namespace) -> object:
    if args.command == "drafts":
        return {"drafts": drafts(layout)}
    if args.command == "draft":
        return draft(layout, args.draft_id)
    if args.command in ("pause", "resume"):
        if args.scope is not None:
            return set_scope_paused(layout, args.scope, args.command == "pause")
        return set_paused(layout, args.project, args.command == "pause")
    if args.action == "preview":
        plan = preview(
            args.destination,
            args.endpoint,
            layout.root,
            python=args.python,
            entry=args.entry,
            core=args.core,
            config=args.service_config,
            native_scope=args.native_scope,
            messaging=args.messaging,
        )
        if args.out is not None:
            with args.out.open("xb") as output:
                output.write(json_bytes(plan))
        return {"plan": plan, "sha256": plan_hash(plan)}
    if args.action == "remove-preview":
        plan = removal_preview(args.destination)
        return {"plan": plan, "sha256": plan_hash(plan)}
    if args.action == "remove":
        return remove(args.destination, args.sha256)
    try:
        value = json.loads(args.plan.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError("plan")
        if "plan" in value:
            value = value["plan"]
            if not isinstance(value, dict):
                raise ValueError("plan")
        return apply(value, args.sha256)
    except (ValueError, OSError) as exc:
        raise HubError(ErrorCode.INVALID_INPUT) from exc
