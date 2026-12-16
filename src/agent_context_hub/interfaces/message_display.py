"""Small MCP views; the ledger and diagnostic HTTP views retain full evidence."""

import ntpath

from agent_context_hub.adapters.message_rounds import items, obj


def available_reply_view(value: dict[str, object]) -> dict[str, object]:
    return {key: value[key] for key in (
        "ready_replies", "ready_replies_total", "untracked_before",
        "ready_replies_unavailable", "read_tracking_unavailable",
    ) if value.get(key)}


def reply_view(page: dict[str, object]) -> dict[str, object]:
    result = {
        "request_id": page["request_id"],
        "text": page["text"],
        "complete": page.get("next_cursor") is None,
    }
    if page.get("next_cursor") is not None:
        result["next_cursor"] = page["next_cursor"]
    if "limit_applied" in page:
        result["limit_applied"] = page["limit_applied"]
    if page.get("whole_reply_shared"):
        result["shared"] = True
        result["note"] = "共用回复，不保证每条消息都得到回答。"
    result.update(available_reply_view(page))
    return result


def task_view(
    result: dict[str, object], *, upgrade_paused: bool = False,
    upgrade_reason: object = None,
) -> dict[str, object]:
    task = obj(result.get("task"))
    state = str(task["state"])
    delivered = bool(task.get("native_root_id"))
    labels = {
        "queued": "已受理，等待送达",
        "waking": "正在唤醒对方",
        "budget_paused": "旧版次数限制下暂停，符合条件的任务会在升级后恢复",
        "blocked": "暂时受阻",
        "not_sent": "未发出",
        "unknown": "结果不明",
        "cancelled": "已取消",
        "abandoned": "已放弃观察",
        "reply_received": "已回复",
        "delivering": "发送中",
        "delivered": "已送达" if delivered else "等待送达确认",
        "awaiting_reply": "已送达，等待回复" if delivered else "等待送达确认",
    }
    view: dict[str, object] = {
        "request_id": task["request_id"],
        "state": state,
        "status": labels.get(state, state),
        "can_resubmit": state == "not_sent",
        "resubmit_policy": "deliberate_new_request" if state == "not_sent"
        else "explicit_new_user_request" if state == "cancelled"
        and task.get("reason") == "user_cancelled"
        else "do_not_replace" if state in ("abandoned", "reply_received")
        else "follow_original",
    }
    if view["resubmit_policy"] == "explicit_new_user_request":
        view["note"] = (
            "原任务已在许可前取消；只有用户明确重新提出请求时才用新键。"
            "原键保持取消，不自动补发。"
        )
    for key in (
        "delivery_status", "execution_status", "reply_read_state", "reply_notice_mode",
        "reply_notice_state", "effective_mode",
    ):
        if key in task:
            view[key] = task[key]
    if "delivery_mode" in task:
        view["requested_mode"] = task["delivery_mode"]
    mode = task.get("effective_mode")
    if mode is not None:
        view["delivery_mode"] = mode
        if delivered and mode == "insert" and state in ("awaiting_reply", "delivered"):
            view["status"] = "已插入，等待共用回复"
    if state in ("awaiting_reply", "delivered") and task.get("execution_status") == "observed":
        view["status"] = "已观察到对方处理，等待回复"
    reason = task.get("reason")
    if state == "abandoned" and reason == "sender_abandoned":
        view["status"] = "发送方已放弃"
        view["note"] = "后续消息可以继续发送。原消息不会撤回或重发。"
    if state == "abandoned" and reason in ("native_round_aborted", "native_round_api_error"):
        view["status"] = (
            "对方处理已中止" if reason == "native_round_aborted" else "对方处理报错中断"
        )
        view["note"] = "Hub 已结束等待。原发送许可保留，任务可能已经执行。"
    if reason not in (None, "native_end_pending", "native_mode_changed"):
        view["reason"] = reason
    barrier = task.get("ordering_barrier")
    if isinstance(barrier, str) and barrier and state not in (
        "reply_received", "not_sent", "cancelled", "abandoned"
    ):
        view["ordering_barrier"] = barrier
        view["barrier_reason"] = task.get("ordering_barrier_reason") or "unknown"
        view["status"] = "等待前一条结果：" + barrier + "（结果不明）"
    if state in ("queued", "waking", "blocked", "budget_paused"):
        if upgrade_paused:
            view.update(paused="upgrade", status="升级暂停", reason=upgrade_reason)
        if task.get("queue_position") is not None:
            view["queue_position"] = task["queue_position"]
    if result.get("wait_reason") == "wait_timeout_task_retained":
        view["timed_out"] = True
    if result.get("wait_reason") == "inbound_waiting":
        view["wait_reason"] = "inbound_waiting"
        view["note"] = "有排队消息等待本对话空闲；请先结束当前处理，继续跟随原回执。"
    page = obj(result.get("reply_page"))
    view.update(available_reply_view(result))
    if page:
        view.update(reply_view(page))
    if state == "blocked" and reason == "origin_chain_ambiguous":
        view.update(
            status="不会发出：来源跨多条任务链",
            note=(
                "这条消息不会自动发出。需要发送时，请等当前处理结束，"
                "由用户在本对话发起一次新处理，在那次处理里用新键发送；"
                "不要在当前处理里换键重发。"
            ),
            resubmit_policy="explicit_new_user_request",
        )
    return view


def peers_view(result: dict[str, object]) -> dict[str, object]:
    peers = []
    for item in items(result.get("sessions")):
        session = obj(item)
        if session.get("kind") == "read_only_source":
            peers.append({k: session.get(k) for k in (
                "session_id", "endpoint", "title", "project", "last_activity",
                "kind", "readable", "sendable", "runtime_status",
            )})
            continue
        project, route = obj(session.get("project")), obj(session.get("native_route"))
        kind = project.get("kind")
        label = {"projectless": "无项目", "unknown": "项目未知"}.get(str(kind))
        label = label or ntpath.basename(str(project.get("directory", "")).rstrip("\\/"))
        peer = {
            "session_id": session["session_id"],
            "endpoint": session["endpoint"],
            "title": session.get("title"),
            "project": label,
            "runtime_status": session.get("runtime_status"),
            "route": route.get("qualification"),
        }
        if route.get("reason") is not None:
            peer["reason"] = route["reason"]
        if session.get("kind") == "message_session":
            extra = ("kind", "readable", "sendable", "last_activity")
            peer.update({k: session.get(k) for k in extra})
        peers.append(peer)
    return {"sessions": peers, "next_cursor": result.get("next_cursor"),
            **({"unavailable_endpoints": result["unavailable_endpoints"]}
               if "unavailable_endpoints" in result else {})}
