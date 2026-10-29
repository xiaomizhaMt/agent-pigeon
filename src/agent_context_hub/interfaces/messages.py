"""Safe, actionable explanations; never interpolate native record or exception text."""

MESSAGES = {
    "snapshot_pruned": (
        "这份历史快照已按用户决定清理，不能再读取。"
        "请改读保留快照，或不带游标读取当前上下文。"
    ),
    "message_dispatch_disabled": "本阶段尚未开放真实派发；加入与绑定记录仍保留。",
    "request_key_conflict": "这个请求标识已经用于另一份任务内容；原回执保留，没有重发。",
    "message_pending": "关联回复尚未有足够证据确认完成，请凭原回执继续查询。",
    "evidence_unavailable": "所选日志或归档证据暂不可用，结果保持未知，不会重发。",
    "caller_identity_unverified": "当前工具调用的会话与轮次身份无法核验。",
    "caller_endpoint_not_allowed": "此方向只允许 Codex 会话发起。",
    "caller_not_bound": "当前会话尚未加入或未获面板确认的收发绑定。",
    "receiver_offline": "接收会话离线或观察已过期；请打开该会话。本次没有发送。",
    "draft_not_found": "草稿不存在或已按保留期限清理。",
    "legacy_pair_unresolved": "旧配对的身份或绑定需要处理；请在面板查看阻断配对并明确解除。",
    "legacy_pair_retired": "这条旧配对已解除；历史保留，不再投递或推进接收。",
    "legacy_copy_unresolved": (
        "旧配对的读取副本尚不能证明可沿用；重新配对前须核对，不能静默回流或隐藏。"
    ),
    "candidate_unverified": "可能相关的同名候选或本端歧义项尚不能核验；请查看本次清单诊断。",
    "codex_inventory_unavailable": "所需的 Codex 会话范围没有完整读出，暂不能排除同名候选。",
    "claude_inventory_unavailable": "所需的 Claude 会话范围没有完整读出，暂不能排除同名候选。",
    "inventory_timeout": "本次清单读取已超出时间预算，结果保持未知；请稍后重新核查。",
    "title_unknown": "当前会话名称无法核验；读取失败不等于未命名。",
    "index_scope_changed": "门控索引对应的启用范围已变化，需要本次服务重新核验。",
    "unsupported_format": "客户端记录格式尚未识别。原文已保留；请查看缺口并等待适配。",
    "client_project_unknown": "项目归属证据不足或结构已变化。请重新核对客户端元数据，不接受手填。",
    "client_project_ambiguous": "有多个同名且同项目的会话，无法唯一选择；请在客户端区分名称。",
    "client_project_changed": "项目归属与确认时不同。配对已停止继续，需要核对原会话。",
    "runtime_identity_required": "需要新的当前会话身份观察；此前的观察已过期或不可用。",
    "runtime_identity_changed": "桌面任务对应的日志实例已变化，旧接收回执不能确认新实例。",
    "target_changed": "目标身份、所选目录、标题或分支发生变化，需先核对。原批次和回执保留。",
    "independent_work_on_both_sides": "两端都有独立新工作；已保留两条分支，等待明确的接续顺序。",
    "delivery_unknown": "接收结果未知，不能自动重读或重发；请核对原批次的原生证据。",
    "peer_delivery_pending": "对端仍有未决接收批次。请先处理对端的接收选择或回执，再继续本端。",
    "history_confirmation": (
        "请明确选择重新接收，或沿用旧实例的已确认历史范围。沿用不表示新实例已读取。"
    ),
    "inheritance_unresolved": (
        "重录记录的继承关系尚未核实。差异与原文已保留，不能按时间跳过或改绑。"
    ),
    "unverified_read_copy_retained": (
        "有读取结果尚不能核验为本配对的副本，已保留；同步时可能带回这部分内容。"
    ),
    "stale_decision": "页面显示的版本已过期，请重新读取后再选择。",
    "metadata_unavailable": "客户端元数据不可读或格式未支持，项目归属保持未知。",
    "workspace_metadata_conflict": "工作区字段互相矛盾，暂不能确认所选文件夹。",
    "folder_evidence_missing": "缺少所选文件夹的正面证据，不能根据工作目录猜测归属。",
    "scratch_metadata_conflict": "临时工作区字段不符合已验证结构，不能推断为无项目。",
    "git_root_mismatch": "Git 根与所选文件夹不一致，此工作区形态尚未验证。",
    "multiple_project_roots": "项目包含多个目录，尚不能唯一确定接续范围。",
    "identity_metadata_ambiguous": "发现多个身份映射，暂不能确定唯一的桌面任务。",
    "nonlocal_source": "此会话未被确认为受支持的本机会话。",
}


def message(code: str | None) -> str | None:
    return MESSAGES.get(code) if code is not None else None
