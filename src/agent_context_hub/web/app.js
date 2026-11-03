"use strict";

/*
 * Agent Context Hub panel.
 * Plain DOM APIs only: titles, names, paths and history are always rendered as text.
 * Every decision sends the revision that was displayed; the service rejects stale ones.
 */

const SVG_NS = "http://www.w3.org/2000/svg";
const POLL_MS = 5000;
const ROUTES = ["inbox", "pairs", "messaging", "sources", "archive", "service"];
const CORE_VIEWS = new Set(["inbox", "pairs", "messaging", "service"]);
const ACTIONABLE_BATCH = new Set(["waiting_user", "blocked", "delivery_unknown", "partial"]);
// A cancelled batch belongs to a retired legacy pair: history only, never pending.
const TERMINAL_BATCH = new Set(["confirmed", "superseded", "cancelled"]);

const state = {
  loaded: false,
  status: null,
  requests: [],
  syncRequests: { pairs: [], capacity: [] },
  pairs: [],
  recoveries: new Map(),
  orders: new Map(),
  recommendations: new Map(),
  differences: new Map(),
  receipts: new Map(),
  pairHistory: new Map(),
  // Legacy bindings without a desktop identity: { items, total, missing } | { error } | null.
  legacy: null,
  successors: new Map(),
  // check_id -> every pair ID that one blocked submission named (the reply carries at most 16).
  legacyChecks: new Map(),
  selected: null,
  selectedError: null,
  candidates: null,
  discovery: null,
  inventory: null,
  diagnoses: null,
  archive: null,
  // B messaging: { status, sessions, tasks, chains } | { error } | null (not loaded yet).
  messaging: null,
};

const ui = {
  route: "inbox",
  param: null,
  csrf: null,
  connection: "connecting",
  lastError: null,
  busy: 0,
  fingerprint: "",
  forms: new Map(),
  // pair_id -> { subject }: the hook block whose order this page saved.
  ordersDone: new Map(),
  deferredRender: false,
  messagingFingerprint: "",
  // Bumped by every messaging read and every decision; only the newest read may apply.
  messagingSeq: 0,
  // Directory pages kept loaded, projects seen, open folds, and reply pages read so far.
  messagingSessionPages: 1,
  messagingProjects: new Map(),
  messagingOpen: new Set(),
  messagingReplies: new Map(),
};

/* ---------- DOM helpers ---------- */

function h(tag, props, ...children) {
  const node = document.createElement(tag);
  if (props) {
    for (const [key, value] of Object.entries(props)) {
      if (value === null || value === undefined || value === false) continue;
      if (key === "class") node.className = value;
      else if (key === "text") node.textContent = String(value);
      else if (key === "dataset") Object.assign(node.dataset, value);
      else if (key.startsWith("on") && typeof value === "function") node.addEventListener(key.slice(2), value);
      else node.setAttribute(key, value === true ? "" : String(value));
    }
  }
  return add(node, children);
}

function add(node, children) {
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false || child === "") continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

/* replaceChildren with the same filtering as h(): native DOM calls turn null into "null". */
function setChildren(node, ...children) {
  node.replaceChildren();
  return add(node, children);
}

function icon(name) {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("class", "icon");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("focusable", "false");
  const use = document.createElementNS(SVG_NS, "use");
  use.setAttribute("href", "#i-" + name);
  svg.append(use);
  return svg;
}

const byId = (id) => document.getElementById(id);
const enc = encodeURIComponent;

/* ---------- Service API ---------- */

class ApiError extends Error {
  constructor(code, serverMessage = null, status = 0) {
    super(code);
    this.code = code;
    this.serverMessage = serverMessage;
    this.status = status;
  }
}

async function api(path, { method = "GET", body } = {}) {
  const headers = {};
  if (method !== "GET" && ui.csrf) headers["X-ACH-CSRF"] = ui.csrf;
  if (body !== undefined) headers["Content-Type"] = "application/json";
  let response;
  try {
    response = await fetch(path, {
      method,
      headers,
      credentials: "same-origin",
      cache: "no-store",
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch (_) {
    throw new ApiError("network");
  }
  let data = null;
  try {
    data = await response.json();
  } catch (_) {
    data = null;
  }
  if (!response.ok) {
    const code = data && typeof data.code === "string" ? data.code
      : response.status === 404 ? "route_unavailable" : "service_unavailable";
    throw new ApiError(code, data && typeof data.message === "string" ? data.message : null, response.status);
  }
  return data;
}

/* ---------- Wording ---------- */

const ENDPOINTS = { codex: "Codex", claude: "Claude" };

const CODE_TEXT = {
  network: "无法连接本机服务。服务可能已关闭；重新启动后请从本机程序重新打开面板。",
  authentication: "面板会话已失效。请从本机程序重新打开面板（例如运行 open 命令）。",
  route_unavailable: "当前服务没有启用这项功能。",
  stale_decision: "页面显示的版本已过期，已重新读取。请核对最新内容后再选择。",
  not_found: "对象已不存在，可能已经处理。已重新读取。",
  invalid_input: "提交内容不符合要求，请刷新后重试。",
  input_too_large: "提交内容过大。",
  service_unavailable: "本机服务暂时无法完成这项操作。",
  runtime_identity_required: "需要新的会话身份核验（有效期 5 分钟）。请先在对应的原会话中提交一次消息（会被拦下并保存原话），再回到这里选择。",
  runtime_identity_unverified: "身份报告与已绑定日志中的记录对不上。请确认操作的是配对的会话；不要重发正文。",
  runtime_identity_changed: "桌面任务对应的日志实例已变化，同步已暂停。旧绑定、批次和回执都保留。",
  client_project_mismatch: "两端的项目归属或项目名称不一致，不能配对。",
  project_directory_confirmation: "两端同名项目的目录不同，请先勾选“已核对”再确认。",
  delivery_unknown: "仍有未完成的接收批次，请先处理该批次。",
  pairing_required: "配对尚未生效。",
  target_busy: "目标正在处理其他操作，请稍后重试。",
  insufficient_evidence: "证据不足，无法完成核对。",
  storage_corrupt: "本地存储校验失败。请停止操作并检查备份。",
  storage_unavailable: "本地存储暂时不可用。",
  index_unavailable: "清单或门控索引暂不可用，无法证明无关。稍后在原会话再提交即可重新核查。",
  candidate_unverified: "可能相关的同名候选或本端歧义项尚不能核验；请查看本次清单诊断。",
  codex_inventory_unavailable: "所需的 Codex 会话范围没有完整读出，暂不能排除同名候选。",
  claude_inventory_unavailable: "所需的 Claude 会话范围没有完整读出，暂不能排除同名候选。",
  inventory_timeout: "本次清单读取已超出时间预算，结果保持未知；请稍后重新核查。",
  title_unknown: "当前会话名称无法核验；读取失败不等于未命名。",
  index_scope_changed: "门控索引对应的启用范围已变化，需要本次服务重新核验。",
  inventory_record_unavailable: "这条会话记录读不出。",
  inventory_identity_unknown: "有会话的身份读不出，或身份元数据互相矛盾。",
  inventory_record_missing: "配置的会话身份在清单里找不到记录。",
  inventory_membership_unknown: "有会话的项目归属读不出。",
  inventory_title_unknown: "有会话的名称读不出。",
  inventory_changed_during_read: "读取期间文件有变化。",
  inventory_incomplete: "清单没有读全。",
  inventory_not_configured: "没有配置客户端元数据，不能读取清单。",
  identity_metadata_conflict: "身份元数据互相矛盾。",
  inventory_record_changed: "读取期间这条记录发生了变化。",
  source_unstable: "来源文件正在变化，请稍后重试。",
  ambiguous_branch: "分支不唯一，无法自动选择。",
  path_unavailable: "路径不可用。",
  path_too_long: "路径过长。",
  configuration: "服务配置有误。",
  already_confirmed: "此项已经确认。",
  capacity_confirmation: "需要先在面板选择接收方式。",
  // Same wording as the service, kept here for statuses that arrive without a message.
  unsupported_format: "客户端记录格式尚未识别。原文已保留；请查看缺口并等待适配。",
  client_project_unknown: "项目归属证据不足或结构已变化。请重新读取项目归属，不接受手填。",
  client_project_ambiguous: "有多个同名且同项目的会话，无法唯一选择；请在客户端区分名称。",
  client_project_changed: "项目归属与确认时不同。配对已停止继续，需要核对原会话。",
  target_changed: "目标身份、所选目录、标题或分支发生变化，需先核对。原批次和回执保留。",
  independent_work_on_both_sides: "两端都有独立新工作；已保留两条分支，等待明确的接续顺序。",
  peer_delivery_pending: "对端仍有未决接收批次。请先处理对端的接收选择或回执，再继续本端。",
  history_confirmation: "请明确选择重新接收，或沿用旧实例的已确认历史范围。沿用不表示新实例已读取。",
  inheritance_unresolved: "重录记录的继承关系尚未核实。差异与原文已保留，不能按时间跳过或改绑。",
  unverified_read_copy_retained: "有读取结果尚不能核验为本配对的副本，已保留；同步时可能带回这部分内容。",
  metadata_unavailable: "客户端元数据不可读或格式未支持，项目归属保持未知。",
  workspace_metadata_conflict: "工作区字段互相矛盾，暂不能确认所选文件夹。",
  folder_evidence_missing: "缺少所选文件夹的正面证据，不能根据工作目录猜测归属。",
  scratch_metadata_conflict: "临时工作区字段不符合已验证结构，不能推断为无项目。",
  git_root_mismatch: "Git 根与所选文件夹不一致，此工作区形态尚未验证。",
  multiple_project_roots: "项目包含多个目录，尚不能唯一确定接续范围。",
  identity_metadata_ambiguous: "发现多个身份映射，暂不能确定唯一的桌面任务。",
  nonlocal_source: "此会话未被确认为受支持的本机会话。",
  legacy_pair_unresolved: "有升级前留下、缺少桌面身份的旧配对，暂不能排除这次提交与它有关。请在“配对”页查看，确认不再需要后解除。",
  legacy_pair_retired: "这条旧配对已解除：历史与回执保留，不再投递正文，也不再推进接收。",
  legacy_copy_unresolved: "这两端以前由旧配对同步过，其中有读取副本无法核验能否沿用。处理之前不能确认，以免把这些内容静默带回或隐藏。",
  draft_not_found: "草稿不存在，或已按保留期限清理。",
  schema_mismatch: "记录格式与已验证的不一致，结果保持未知。",
  message_too_large: "消息超过单次上限。请改为引用原文。",
  reply_cursor_invalid: "续读位置无效，或回复已经变化。请重新读取。",
  revision_conflict: "页面显示的版本已过期，已重新读取。请核对最新状态后再操作。",
  already_submitted: "这条任务已经发出或已经处理过，不能再取消。已重新读取。",
  invalid_action: "这条任务现在不能放弃（可能已经拿到回复或已经结束）。已重新读取。",
  cursor_snapshot_changed: "列表在读取期间有变化，已重新读取。",
  invalid_cursor: "续读位置无效，已重新读取。",
  session_inventory_unavailable: "这次没能读全客户端的会话清单，结果暂时未知，不等于没有会话。稍后会自动重读。",
  retired_api: "这是旧版传话接口，已经停用。",
  message_observer_unavailable: "后台调度这次出错，会自动重试；已发出的任务不会因此重发。",
};

const REASONS = {
  ready: ["已放行", "已配对，没有待接收内容。"],
  read_required: ["已放行并附读取通知", "模型会按通知读取待接收批次；接收以原生读取证据核对。"],
  unrelated: ["已放行", "与本工具无关的会话。"],
  outside_scope: ["已放行", "不在启用范围内，且与现有配对无关。"],
  pairing_pending: ["等待配对决定", "发现同项目（或两端都无项目）的同名会话，需要你决定是否配对。"],
  waiting_user: ["等待选择接收方式", "有内容待发往接收会话，需要你选择接收方式。"],
  blocked: ["接收批次已暂停", "批次暂停期间，两端的新提交都会被拦下；可改选“使用引用”。"],
  delivery_unknown: ["接收结果未知", "需要你决定是否再次提供这个批次。"],
  partial: ["只核验了部分接收", "需要你决定是否再次提供这个批次。"],
  peer_delivery_pending: ["对端批次未完成", "另一端有未完成的接收批次，需要先在那一端完成读取和核验；暂停批次不会解除这项拦截。"],
  runtime_identity_changed: ["日志实例已变化", "同步已暂停，需要在面板处理迁移。"],
  independent_work_on_both_sides: ["两端都有新工作", "需要选择两端新增内容的先后顺序。"],
  title_unknown: ["读不到会话名称", "读取失败不等于未命名，无法判断是否有同名候选，因此先拦下。"],
  index_unavailable: ["清单结果不可用", "本次清单或门控索引不可用，暂不能证明无关；稍后在原会话再提交即可重新核查。"],
  candidate_unverified: ["同名候选无法核验", "有可能与这个会话同名的会话读不出名称、项目或身份，暂不能排除。查看诊断可知是哪几个会话。"],
  codex_inventory_unavailable: ["Codex 会话没有读全", "所需的 Codex 会话范围没有完整读出，暂不能排除同名候选。"],
  claude_inventory_unavailable: ["Claude 会话没有读全", "所需的 Claude 会话范围没有完整读出，暂不能排除同名候选。"],
  inventory_timeout: ["清单读取超时", "本次读取超出时间预算，结果保持未知；稍后在原会话再提交即可重新核查。"],
  index_scope_changed: ["启用范围已变化", "离线索引对应的启用范围与当前配置不同，需要服务重新核验。"],
  legacy_pair_unresolved: ["旧配对待处理", "有升级前留下、缺少桌面身份的旧配对，暂不能排除这个会话与它有关。解除旧配对后，回到原会话重新提交即可。"],
};

const DELIVERY_STATUS = {
  waiting_user: ["等待选择", "warn"],
  prepared: ["已准备", "info"],
  offered: ["已发出读取通知", "info"],
  receiving: ["读取中", "info"],
  partial: ["部分接收", "warn"],
  confirmed: ["已核验接收", "ok"],
  delivery_unknown: ["结果未知", "danger"],
  blocked: ["已暂停", "plain"],
  superseded: ["已被替代", "plain"],
  cancelled: ["已作废", "plain"],
};

const BATCH_LEAD = {
  waiting_user: (t) => `有内容等待发往 ${t} 会话。无法可靠估计该会话的剩余容量，请选择接收方式。`,
  blocked: (t) => `本批次已暂停，不会向 ${t} 会话提供正文。两端的新提交仍会被拦下，直到你改选“使用引用”。`,
  delivery_unknown: (t) => `${t} 会话的接收结果未知（例如服务在读取途中重启）。不会自动重读或重发；选择“使用引用”会再次提供本批次，可能产生重复读取。`,
  partial: (t) => `${t} 会话只核验了部分内容。选择“使用引用”会再次提供本批次；已核验的范围保留。`,
  prepared: (t) => `已准备好。下次在 ${t} 会话提交消息时，模型会收到读取通知并按需逐块读取。`,
  offered: (t) => `已向 ${t} 会话发出读取通知，等待原生读取证据。`,
  receiving: (t) => `${t} 会话正在读取，等待原生读取证据核对。`,
  cancelled: () => "旧配对已解除，本批次随之作废：不再提供正文，也不再推进接收。已核验的回执保留。",
};

/* Legacy bindings: the service decides who is blocked; these only explain it. */
const LEGACY_ASSOCIATION = {
  verified: ["桌面身份已确定", "ok", "已按客户端记录确定它的桌面任务，所以只拦它自己的会话。这只用来判断该拦哪些会话，不会恢复同步。"],
  unresolved: ["桌面身份未确定", "warn", "还没有找到能确定它属于哪个桌面任务的客户端记录，因此暂不能排除任何未配对的 Claude 会话。"],
  identity_enumeration_unverified: ["暂不能确定桌面身份", "warn", "Claude 会话没有读全，或有记录读不出。读全并核验唯一之前，不确定它的桌面任务。"],
  legacy_association_conflict: ["桌面身份有冲突", "danger", "客户端记录互相矛盾，或核验期间记录刚好变化，暂不采用。稍后可以重新核验。"],
};

const LEGACY_IMPACT = {
  all_unbound_claude: ["拦下所有未配对的 Claude 会话", "danger"],
  members_only: ["只拦它自己的会话", "warn"],
  none: ["不再拦截", "plain"],
};

const RANGE_WARNING = {
  from_boundaries_skips_unsynced_old_work: "选「从现在开始」，不会补上旧配对最后一次同步之后、两边尚未同步的内容。",
  full_history_may_repeat: "选「补齐」完整历史，可能把以前已经同步过的内容再送一遍。",
};
const RANGE_WARNINGS = Object.keys(RANGE_WARNING);

const KIND_LABEL = {
  user: "用户", assistant: "助手", tool_call: "工具调用", tool_result: "工具结果", thinking: "思考",
  configuration: "配置", compaction: "压缩摘要", blocked_input: "被拦输入", metadata: "元数据", unknown: "未识别",
};
const FOLDED_KINDS = new Set(["thinking", "configuration", "metadata"]);
const TEXT_LIMIT = 6000;

const GAP_LABEL = {
  unresolved_parent: "父记录未解析",
  source_generation_changed_unobserved_interval: "源文件换代，中间有未观察的区间",
  duplicate_native_id: "原生记录 ID 重复",
  branch_structure_unresolved: "分支结构未解析",
  active_branch_unknown: "当前分支未知",
};

const VERIFY_LABEL = {
  snapshot_id: "快照",
  status: "归档状态",
  source_status: "源文件",
  gap_total: "缺口",
  gap_summary: "缺口分类",
  interpretation_complete: "解析完整",
  active_view_confirmed: "当前视图已确认",
};

function gapLabel(code) {
  if (GAP_LABEL[code]) return GAP_LABEL[code];
  return code.startsWith("dependency_") ? `外置依赖：${code.slice("dependency_".length)}` : code;
}

function gapSummaryText(summary) {
  return summary.map((gap) => `${gapLabel(gap.code)} ${gap.count}（阻断 ${gap.blocking_count}）`).join("；");
}

function explain(error) {
  const code = error && error.code;
  return CODE_TEXT[code] || (error && error.serverMessage) || "操作未完成。请刷新后核对当前状态。";
}

function codeText(code) {
  return CODE_TEXT[code] || `状态代码：${code}`;
}

function reasonInfo(code) {
  return REASONS[code] || [codeTitle(code), codeText(code)];
}

function codeTitle(code) {
  const titles = {
    runtime_identity_changed: "日志实例已变化，同步已暂停",
    unverified_read_copy_retained: "有读取结果未能核验为副本",
    independent_work_on_both_sides: "两端都有新工作",
    delivery_unknown: "接收结果未知",
    peer_delivery_pending: "对端批次未完成",
    client_project_unknown: "项目归属未知",
    client_project_ambiguous: "同名会话不唯一",
    client_project_changed: "项目归属已变化",
    client_project_mismatch: "项目归属不一致",
    runtime_identity_required: "需要身份核验",
    runtime_identity_unverified: "身份核验未通过",
    target_changed: "目标已变化",
    unsupported_format: "记录格式未识别",
    stale_decision: "状态已变化",
    legacy_pair_unresolved: "旧配对待处理",
    legacy_pair_retired: "旧配对已解除",
    legacy_copy_unresolved: "旧读取副本无法核验",
  };
  return titles[code] || "已拦下";
}

/* ---------- Formatting ---------- */

const endpointName = (endpoint) => ENDPOINTS[endpoint] || endpoint || "未知端";
const shortId = (id, length = 8) => (id ? String(id).slice(0, length) : "—");
const number = (value) => (value === null || value === undefined ? "—" : Number(value).toLocaleString("zh-CN"));

function bytes(value) {
  if (value === null || value === undefined) return "—";
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KiB`;
  return `${(value / 1024 / 1024).toFixed(2)} MiB`;
}

function when(seconds) {
  if (!seconds) return "—";
  return new Date(seconds * 1000).toLocaleString("zh-CN", { hour12: false });
}

function ago(seconds) {
  if (!seconds) return "尚未检查";
  const delta = Math.max(0, Date.now() / 1000 - seconds);
  if (delta < 10) return "刚刚";
  if (delta < 60) return `${Math.round(delta)} 秒前`;
  if (delta < 3600) return `${Math.round(delta / 60)} 分钟前`;
  if (delta < 86400) return `${Math.round(delta / 3600)} 小时前`;
  return when(seconds);
}

function isoTime(value) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString("zh-CN", { hour12: false });
}

function countdown(expires) {
  const left = Math.round(expires - Date.now() / 1000);
  if (left <= 0) return "已过期";
  return `剩余 ${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}`;
}

function receivedBytes(ranges) {
  return (ranges || []).reduce((sum, range) => sum + Math.max(0, range.end - range.start), 0);
}

/* ---------- Components ---------- */

function badge(label, tone = "plain") {
  return h("span", { class: `badge ${tone}`, text: label });
}

function endpointChip(endpoint) {
  return h("span", { class: `chip ${endpoint === "codex" || endpoint === "claude" ? endpoint : ""}`, text: endpointName(endpoint) });
}

function copyButton(text, label = "复制") {
  return h("button", {
    class: "btn ghost tiny", type: "button", title: label, "aria-label": label,
    onclick: async () => {
      try {
        await navigator.clipboard.writeText(text);
        toast("已复制。", "ok", 2500);
      } catch (_) {
        toast("复制失败，请手动选择文本。", "error");
      }
    },
  }, icon("copy"));
}

function idTag(id) {
  if (!id) return h("span", { class: "muted", text: "—" });
  return h("span", { class: "id" }, h("code", { title: id, text: shortId(id) }), copyButton(id, "复制完整 ID"));
}

function fact(label, value) {
  if (value === null || value === undefined || value === false) return null;
  return [h("dt", { text: label }), h("dd", null, value)];
}

function callout(tone, title, body, ...extra) {
  const icons = { warn: "alert", danger: "alert", info: "info", ok: "check" };
  return h("div", { class: `callout ${tone}` }, icon(icons[tone] || "info"),
    h("div", { class: "callout-body" },
      title ? h("strong", { text: title }) : null,
      typeof body === "string" ? h("p", { text: body }) : body,
      extra));
}

function cardHead(kind, title, status, sub) {
  return h("header", { class: "card-head" },
    h("div", { class: "card-titles" },
      h("span", { class: "kind", text: kind }),
      h("h3", { text: title || "（未命名）" }),
      sub ? h("p", { class: "card-sub", text: sub }) : null),
    status);
}

function metaLine(items) {
  return h("div", { class: "hint" }, items.filter(Boolean).map(([label, value], index) => [
    index ? " · " : "",
    `${label} `,
    typeof value === "string" && value.length > 12 ? idTag(value) : String(value),
  ]));
}

function pageHead(title, subtitle, ...actions) {
  return h("header", { class: "page-head" },
    h("div", null, h("h1", { text: title }), subtitle ? h("p", { class: "subtitle", text: subtitle }) : null),
    actions.length ? h("div", { class: "page-actions" }, actions) : null);
}

function sectionHead(title, description, ...actions) {
  return h("div", { class: "section-head" },
    h("div", null, h("h2", { text: title }), description ? h("p", { text: description }) : null),
    actions.length ? h("div", { class: "page-actions" }, actions) : null);
}

function emptyState(title, text) {
  return h("div", { class: "empty" }, h("strong", { text: title }), text ? h("p", { text }) : null);
}

function button(label, { tone = "secondary", size = "", iconName = null, onClick, disabled = false } = {}) {
  return h("button", {
    class: `btn ${tone} ${size}`.trim(), type: "button", disabled, onclick: onClick,
  }, iconName ? icon(iconName) : null, label);
}

function refreshButton(handler) {
  const node = button("刷新", { iconName: "refresh" });
  node.addEventListener("click", async () => {
    node.disabled = true;
    try {
      await (handler ? handler() : refresh({ force: true }));
    } finally {
      node.disabled = false;
    }
  });
  return node;
}

function formFor(key, defaults) {
  if (!ui.forms.has(key)) ui.forms.set(key, { ...defaults });
  return ui.forms.get(key);
}

function choiceGroup(legend, name, options, value, onChange, disabled = false) {
  const set = h("fieldset", { class: "choices" }, h("legend", { text: legend }));
  for (const [id, title, detail] of options) {
    const input = h("input", { type: "radio", name, value: id, checked: value === id, disabled });
    const label = h("label", { class: `choice${value === id ? " selected" : ""}${disabled ? " disabled" : ""}` },
      input, h("span", { class: "choice-text" }, h("strong", { text: title }), detail ? h("small", { text: detail }) : null));
    input.addEventListener("change", () => {
      for (const item of set.querySelectorAll(".choice")) {
        item.classList.toggle("selected", item.querySelector("input").checked);
      }
      onChange(id);
    });
    set.append(label);
  }
  return set;
}

function checkLine(text, checked, onChange) {
  const input = h("input", { type: "checkbox", checked });
  input.addEventListener("change", () => onChange(input.checked));
  return h("label", { class: "check" }, input, h("span", { text }));
}

function fieldChips(label, names) {
  if (!names || !names.length) return null;
  return h("div", { class: "fields" }, h("span", { text: label }), names.map((name) => h("code", { class: "field-name", text: name })));
}

function toast(text, tone = "info", timeout = 6000) {
  const node = h("div", { class: `toast ${tone}`, role: tone === "error" ? "alert" : "status" },
    h("span", { text }),
    h("button", { type: "button", "aria-label": "关闭提示", onclick: () => node.remove() }, icon("x")));
  byId("toasts").append(node);
  // Success notes clear quickly so they do not sit over the next control for long.
  const life = tone === "error" ? timeout * 2 : tone === "ok" ? Math.min(timeout, 4000) : timeout;
  if (timeout) setTimeout(() => node.remove(), life);
}

function locate(id) {
  const target = byId(id);
  if (!target) {
    toast("这一项已经处理，或不在当前列表中。", "info");
    return;
  }
  target.scrollIntoView({ behavior: "smooth", block: "center" });
  target.classList.remove("flash");
  void target.offsetWidth;
  target.classList.add("flash");
}

/* Two-step confirmation for choices that are hard to undo. */
function confirmInline(host, message, confirmLabel, onConfirm) {
  const original = [...host.childNodes];
  const restore = () => host.replaceChildren(...original);
  host.replaceChildren(h("div", { class: "confirm-row" },
    h("p", { text: message }),
    button(confirmLabel, { tone: "danger", onClick: onConfirm }),
    button("返回", { tone: "ghost", onClick: restore })));
}

/* ---------- Data loading ---------- */

/* Same rule as the service: an open pair whose Claude side has no desktop identity. */
function lacksDesktop(pair) {
  if (pair.state !== "proposed" && pair.state !== "active") return false;
  const claude = [pair.members.left, pair.members.right].find((member) => member.identity.endpoint === "claude");
  return !pair.claude_desktop_id && !(claude && claude.client_project && claude.client_project.desktop_id);
}

/*
 * Retired history can fill the first pages, so an open binding may sit further on. The first
 * page is always read; later ones only while a desktop-less pair still lacks its row (the
 * guard version is needed to retire it).
 */
async function loadLegacy(pairs) {
  const wanted = new Set(pairs.filter(lacksDesktop).map((pair) => pair.pair_id));
  const items = [];
  let total = 0;
  try {
    for (let start = 0, page = 0; start !== null && (page === 0 || wanted.size) && page < 50; page += 1) {
      const data = await api(`/v1/legacy/pairs?start=${start}&limit=100`);
      items.push(...data.items);
      total = data.total;
      for (const item of data.items) wanted.delete(item.pair_id);
      start = data.next_start;
    }
  } catch (error) {
    if (error.code === "authentication" || error.code === "network") throw error;
    return error.code === "route_unavailable" ? null : { error };
  }
  return { items, total, missing: [...wanted] };
}

async function loadCore() {
  const [status, requests] = await Promise.all([api("/v1/status"), api("/v1/requests")]);
  let syncRequests = { pairs: [], capacity: [] };
  let pairs = [];
  let legacy = null;
  const recoveries = new Map();
  if (status.sync_controls_available) {
    const [reviews, catalog] = await Promise.all([api("/v1/sync/requests"), api("/v1/sync/pairs")]);
    legacy = await loadLegacy(catalog.pairs);
    pairs = catalog.pairs;
    // Decided batches leave the review list; keep the ones a hook result still waits on.
    const listed = new Set(reviews.capacity.map((d) => d.delivery_id));
    const waiting = [...new Set(Object.values(status.native_last_results || {})
      .map((result) => result && result.delivery_id)
      .filter((id) => id && !listed.has(id)))];
    const extra = await Promise.all(waiting.map(async (id) => {
      try {
        return await api(`/v1/sync/deliveries/${enc(id)}`);
      } catch (error) {
        if (error.code === "authentication" || error.code === "network") throw error;
        return null;
      }
    }));
    syncRequests = { ...reviews, capacity: [...reviews.capacity, ...extra.filter(Boolean)] };
    const paused = pairs.filter((p) => p.state === "active" && p.issue === "runtime_identity_changed");
    await Promise.all(paused.map(async (pair) => {
      try {
        recoveries.set(pair.pair_id, (await api(`/v1/sync/pairs/${enc(pair.pair_id)}/recoveries`)).recoveries);
      } catch (error) {
        if (error.code === "authentication" || error.code === "network") throw error;
        recoveries.set(pair.pair_id, null);
      }
    }));
  }
  return { status, requests, syncRequests, pairs, recoveries, legacy };
}

async function refresh({ force = false } = {}) {
  if (ui.connection === "expired") return;
  let data;
  try {
    data = await loadCore();
  } catch (error) {
    noteFailure(error);
    return;
  }
  const recovered = ui.connection !== "online";
  ui.connection = "online";
  ui.lastError = null;
  const fingerprint = JSON.stringify([data.status, data.requests, data.syncRequests, data.pairs, [...data.recoveries], data.legacy]);
  const changed = fingerprint !== ui.fingerprint;
  if (changed) {
    ui.fingerprint = fingerprint;
    Object.assign(state, data, { loaded: true });
  }
  renderChrome();
  if (CORE_VIEWS.has(ui.route) && (force || changed || recovered)) {
    if (!force && editing()) ui.deferredRender = true;
    else renderView();
  } else if (recovered) {
    renderView();
  }
}

function noteFailure(error) {
  const before = ui.connection;
  ui.lastError = error;
  ui.connection = error.code === "authentication" ? "expired" : error.code === "network" ? "offline" : "error";
  renderChrome();
  if (before !== ui.connection) renderView();
}

function editing() {
  const active = document.activeElement;
  return !!active && byId("view").contains(active) && (active.matches("input[type=text], input[type=search], textarea"));
}

async function act(scope, task, { success } = {}) {
  const controls = scope ? [...scope.querySelectorAll("button, input, textarea")] : [];
  const previous = controls.map((control) => [control, control.disabled]);
  for (const control of controls) control.disabled = true;
  ui.busy += 1;
  let ok = false;
  try {
    await task();
    ok = true;
    if (success) toast(success, "ok");
  } catch (error) {
    reportError(error);
  } finally {
    ui.busy -= 1;
    await refresh({ force: true });
    for (const [control, disabled] of previous) if (control.isConnected) control.disabled = disabled;
  }
  return ok;
}

function reportError(error) {
  if (error.code === "authentication") {
    ui.connection = "expired";
    renderChrome();
  }
  toast(explain(error), "error");
}

/* ---------- Inbox model ---------- */

const pairById = (id) => state.pairs.find((pair) => pair.pair_id === id) || null;
const nativeResults = () => Object.entries((state.status && state.status.native_last_results) || {});

/* The newest blocked hook result asking for an order on this pair, if any. */
function orderBlock(pairId) {
  let found = null;
  for (const [, result] of nativeResults()) {
    if (!result || result.reason !== "independent_work_on_both_sides" || result.pair_id !== pairId) continue;
    if (!found || (result.subject_revision ?? -1) > (found.subject_revision ?? -1)) found = result;
  }
  return found;
}

/*
 * A block is handled when this page saved an order for that same block, or when the pair's
 * saved order was chosen at the block's version or later: that decision already placed the
 * work the block was raised for. A block raised after the decision carries a newer version
 * and stays open. Without subject_revision nothing is inferred from the server state.
 */
function orderHandledFor(block) {
  if (!block || !block.pair_id) return false;
  const subject = block.subject_revision ?? null;
  const done = ui.ordersDone.get(block.pair_id);
  if (done && done.subject === subject) return true;
  const pair = pairById(block.pair_id);
  return subject !== null && !!pair && !!pair.last_order && pair.last_order.displayed_revision >= subject;
}

const orderHandled = (pairId) => orderHandledFor(orderBlock(pairId));

/* A preview read at the pair's current version that shows new work on both sides. */
function freshOrderPreview(pairId) {
  const pair = pairById(pairId);
  const preview = state.orders.get(pairId);
  return pair && preview && preview.revision === pair.revision
    && preview.left_new.length && preview.right_new.length ? preview : null;
}

/* A current two-sided preview always needs a choice, whatever an older hook block said. */
const orderPending = (pairId) => !!freshOrderPreview(pairId) || !orderHandled(pairId);

function orderPairIds() {
  const ids = new Set();
  for (const [, result] of nativeResults()) {
    if (result && result.reason === "independent_work_on_both_sides" && result.pair_id) ids.add(result.pair_id);
  }
  for (const [id, preview] of state.orders) {
    if (preview.left_new.length && preview.right_new.length) ids.add(id);
  }
  return [...ids].filter((id) => {
    const pair = pairById(id);
    return pair && pair.state === "active" && !pair.issue;
  });
}

const legacyItems = () => (state.legacy && !state.legacy.error ? state.legacy.items || [] : []);
const legacyById = (id) => legacyItems().find((item) => item.pair_id === id) || null;

/*
 * The service's row for a desktop-less pair, or a placeholder when that row could not be read.
 * A placeholder can't be retired (no guard version) but is never shown as a syncable pair.
 */
function legacyFor(pair) {
  const row = legacyById(pair.pair_id);
  if (row) return row;
  if (!lacksDesktop(pair)) return null;
  return {
    pair_id: pair.pair_id, revision: pair.revision, guard_revision: null, state: pair.state,
    recorded_title: pair.title, association_status: null, desktop_id: null, impact: null,
    pristine_proposal: null, can_retire: false, retirement: null, unloaded: true,
    members: [pair.members.left, pair.members.right].map((m) => ({ endpoint: m.identity.endpoint, session_id: m.identity.session_id })),
  };
}

/* Open legacy bindings and proposals, in the order of the pair list. */
const openLegacy = () => state.pairs.map(legacyFor).filter((item) => item && item.state !== "retired");

/*
 * Earlier retired bindings that shared a member with this proposal. A re-pair can then
 * skip unsynced old work or repeat synced history, so its range choice needs the warning.
 */
function retiredRelatives(pair) {
  const members = [pair.members.left.identity, pair.members.right.identity];
  return state.pairs.filter((old) => old.state === "retired" && old.pair_id !== pair.pair_id
    && [old.members.left.identity, old.members.right.identity].some((a) => members.some((b) => a.endpoint === b.endpoint && a.session_id === b.session_id)));
}

function inboxModel() {
  const pairing = state.syncRequests.pairs || [];
  const batches = (state.syncRequests.capacity || []).filter((d) => !TERMINAL_BATCH.has(d.status));
  // A legacy binding cannot migrate or continue; its own card offers the only way out.
  const current = state.pairs.filter((p) => p.state === "active" && !legacyFor(p));
  const paused = current.filter((p) => p.issue === "runtime_identity_changed");
  const issues = current.filter((p) => p.issue && p.issue !== "runtime_identity_changed");
  const orders = orderPairIds();
  const diagnostics = (state.requests || []).filter((r) => r.state === "pending");
  // Proposals among them already arrive as pairing requests; only bindings need a card here.
  const legacy = openLegacy().filter((item) => item.state === "active");
  const count = pairing.length
    + batches.filter((d) => ACTIONABLE_BATCH.has(d.status)).length
    + paused.length + issues.length
    + orders.filter(orderPending).length
    + diagnostics.length
    + legacy.length;
  return { pairing, batches, paused, issues, orders, diagnostics, legacy, count };
}

/* ---------- Chrome ---------- */

function renderChrome() {
  for (const link of document.querySelectorAll("nav a")) {
    if (link.dataset.route === ui.route) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  const count = state.loaded ? inboxModel().count : 0;
  byId("count-inbox").textContent = count ? String(count) : "";
  document.title = count ? `(${count}) Agent Context Hub` : "Agent Context Hub";
  const labels = {
    connecting: "正在连接本机服务…",
    online: "本机服务已连接",
    offline: "无法连接本机服务",
    expired: "面板会话已失效",
    error: "服务返回错误",
  };
  byId("connection-dot").className = `dot ${ui.connection}`;
  byId("connection-text").textContent = labels[ui.connection] || "";
  byId("side-foot").title = (labels[ui.connection] || "")
    + (state.status && state.status.store_directory ? `\n数据目录：${state.status.store_directory}` : "");
}

function connectionBanner() {
  const texts = {
    connecting: ["正在连接本机服务…", ""],
    offline: ["无法连接本机服务", "服务可能已关闭。已启用的入口会拦下相关会话的提交；重新启动服务后，请从本机程序重新打开面板。服务离线时可以用暂停命令解除，见“服务”页。"],
    expired: ["面板会话已失效", "服务可能已重启。请从本机程序重新打开面板（例如运行 open 命令）；已保存的选择不受影响。"],
    error: ["服务返回错误", ui.lastError ? explain(ui.lastError) : ""],
  };
  const text = texts[ui.connection];
  if (!text) return null;
  return h("div", { class: `banner${ui.connection === "connecting" ? " connecting" : ""}`, role: "status" },
    icon(ui.connection === "connecting" ? "info" : "alert"),
    h("div", { class: "callout-body" }, h("strong", { text: text[0] }), text[1] ? h("p", { text: text[1] }) : null));
}

const VIEWS = {
  inbox: viewInbox,
  pairs: viewPairs,
  sources: viewSources,
  messaging: viewMessaging,
  archive: viewArchive,
  service: viewService,
};

function renderView() {
  ui.deferredRender = false;
  byId("view").replaceChildren((VIEWS[ui.route] || viewInbox)());
  updateCountdowns(false);
}

/* Ticks every second. A preview that just expired re-renders, so its old choices disappear. */
function updateCountdowns(rerender = true) {
  let expired = false;
  for (const node of document.querySelectorAll("[data-expires]")) {
    const expires = Number(node.dataset.expires);
    const over = expires <= Date.now() / 1000;
    node.textContent = countdown(expires);
    node.classList.toggle("danger", over);
    expired = expired || over;
  }
  if (rerender && expired && CORE_VIEWS.has(ui.route) && !ui.busy && !editing()) renderView();
}

/* ---------- Inbox ---------- */

function viewInbox() {
  const page = h("div", { class: "page" },
    pageHead("待处理", "需要你决定的配对、接收方式、迁移和顺序。关闭页面不会替你做选择；未决事项在下次提交时仍会提示。", refreshButton()));
  const banner = connectionBanner();
  if (banner) page.append(banner);
  if (!state.loaded) return page;
  const model = inboxModel();
  const summary = blockedSummary();
  if (summary) page.append(summary);
  const cards = [
    ...model.legacy.map(legacyCard),
    ...model.pairing.map(pairingCard),
    ...model.batches.map((d) => batchCard(d)),
    ...model.paused.map(recoveryCard),
    ...model.issues.map(issueCard),
    ...model.orders.map(orderCard),
    ...model.diagnostics.map(diagnosticCard),
  ].filter(Boolean);
  if (cards.length) page.append(h("div", { class: "stack" }, cards));
  else {
    const hooks = state.status && state.status.capabilities && state.status.capabilities.native_hooks;
    page.append(emptyState("没有需要处理的事项", hooks
      ? "原会话的提交被拦下时，原因和需要你做的选择会出现在这里。"
      : "当前服务没有配置原生入口。显式同步或诊断请求需要确认时，也会出现在这里。"));
  }
  return page;
}

function cardIdFor(result) {
  if (!result) return null;
  if (result.reason === "pairing_pending" && result.pair_id) return `pair-${result.pair_id}`;
  if (result.reason === "runtime_identity_changed" && result.pair_id) return `recovery-${result.pair_id}`;
  if (result.reason === "independent_work_on_both_sides" && result.pair_id) return `order-${result.pair_id}`;
  if (result.reason === "legacy_pair_unresolved") {
    const open = (result.legacy_pair_ids || []).find((id) => {
      const pair = pairById(id);
      const item = pair && legacyFor(pair);
      return item && item.state === "active";
    });
    return open ? `legacy-${open}` : null;
  }
  if (result.delivery_id) return `delivery-${result.delivery_id}`;
  if (result.pair_id) return `pair-${result.pair_id}`;
  return null;
}

/*
 * Every pair one blocked submission named. The reply lists at most 16; a longer list is read
 * once from that check, page by page, and kept under its check_id. Unknown until fully read.
 */
function legacyCheckIds(result) {
  const listed = result.legacy_pair_ids || [];
  if (listed.length >= result.legacy_total) return listed;
  if (!result.legacy_check_id) return null;
  let entry = state.legacyChecks.get(result.legacy_check_id);
  if (!entry) {
    entry = { status: "loading" };
    state.legacyChecks.set(result.legacy_check_id, entry);
    (async () => {
      const ids = [];
      for (let start = 0, page = 0; start !== null; page += 1) {
        if (page >= 50) throw new ApiError("input_too_large");
        const data = await api(`/v1/legacy/checks/${enc(result.legacy_check_id)}?start=${start}&limit=100`);
        ids.push(...data.items.map((item) => item.pair_id));
        start = data.next_start;
      }
      return ids;
    })()
      .then((ids) => {
        entry.status = "ready";
        entry.ids = ids;
      })
      .catch((error) => {
        entry.status = "error";
        entry.error = error;
      })
      .finally(() => {
        if (ui.route !== "inbox") return;
        if (ui.busy || editing()) ui.deferredRender = true;
        else renderView();
      });
  }
  return entry.status === "ready" ? entry.ids : null;
}

/* A hook result stays until the next submission; say so when its cause is already handled. */
function handledNote(result) {
  const pair = result.pair_id ? pairById(result.pair_id) : null;
  const delivery = result.delivery_id
    ? (state.syncRequests.capacity || []).find((d) => d.delivery_id === result.delivery_id) : null;
  if (result.reason === "pairing_pending" && pair && pair.state !== "proposed") return "已处理，回到原会话重新提交即可。";
  if (result.reason === "runtime_identity_changed" && pair && !pair.issue) return "已处理，回到原会话重新提交即可。";
  if (result.reason === "independent_work_on_both_sides" && orderHandledFor(result)) {
    return "已选择顺序，回到原会话重新提交即可。";
  }
  if (result.reason === "legacy_pair_unresolved") {
    // Only the complete list of that check, every pair of it retired, counts; anything unknown stays open.
    // While a listed pair is still open the answer is already "no", so the rest is read only after that.
    const retired = (id) => (pairById(id) || {}).state === "retired";
    const listed = result.legacy_pair_ids || [];
    if (!listed.length || !listed.every(retired)) return null;
    const ids = legacyCheckIds(result);
    const done = !!ids && ids.length === result.legacy_total && ids.every(retired);
    return done ? "这次拦下所涉及的旧配对都已解除，回到原会话重新提交即可。" : null;
  }
  if (delivery && delivery.status === "cancelled") return "这个批次已随旧配对解除而作废，不需要处理。";
  if (delivery && (delivery.status === "confirmed" || delivery.status === "superseded")) {
    return "这个批次已经结束，回到原会话重新提交即可。";
  }
  if (["waiting_user", "blocked", "delivery_unknown", "partial"].includes(result.reason) && delivery && delivery.status === "prepared") {
    return "已选择使用引用，在接收会话提交下一条消息时读取。";
  }
  return null;
}

function blockedSummary() {
  const rows = nativeResults().filter(([, result]) => result && result.allowed === false);
  if (!rows.length) return null;
  return h("section", { class: "notice-panel", "aria-labelledby": "blocked-title" },
    h("div", { class: "notice-head" }, icon("alert"), h("h2", { id: "blocked-title", text: "被拦下的提交" })),
    h("p", { class: "hint", text: "各入口在本次服务运行期间的最近一次判定。被拦的原话已保存为草稿；处理完下面的事项后，回到原会话重新提交即可。" }),
    h("ul", { class: "reason-list" }, rows.map(([scope, result]) => {
      const [title, detail] = reasonInfo(result.reason);
      const target = cardIdFor(result);
      const handled = handledNote(result);
      return h("li", null,
        h("div", { class: "reason-line" }, h("strong", { text: title }), h("span", { class: "chip", text: `入口 ${scope}` }),
          handled ? badge("已处理", "ok") : null),
        h("span", { class: "muted", text: handled || detail }),
        (target && !handled) || result.inventory_check_id || result.legacy_check_id
          ? h("div", { class: "reason-actions" },
            target && !handled ? button("定位", { size: "small", iconName: "target", onClick: () => locate(target) }) : null,
            result.inventory_check_id
              ? button("查看诊断", { size: "small", onClick: () => showDiagnosis(result.inventory_check_id) }) : null,
            result.legacy_check_id
              ? button(`查看旧配对（${number(result.legacy_total)}）`, { size: "small", onClick: () => showLegacyCheck(result.legacy_check_id) }) : null)
          : null);
    })));
}

function membershipText(project) {
  if (!project || project.kind === "unknown") return "未知";
  if (project.kind === "projectless") return "明确未归入项目";
  return project.name || "未命名项目";
}

function displayDirectory(project) {
  return project ? project.display_directory || project.directory : null;
}

/*
 * Names come first; native IDs and capture details sit in a fold. "本机已保存" is the Hub's
 * own snapshot of the log, never the peer's reception or a client-side archive.
 */
function memberPanel(pair, side, { ranges = false, hint = null } = {}) {
  const member = pair.members[side];
  const project = member.client_project;
  const directory = project && project.kind === "project" ? displayDirectory(project) : null;
  const saved = `${number(member.baseline_parts)} 个普通片段`
    + (hint && hint.last_record_at ? ` · 最后一条 ${isoTime(hint.last_record_at)}` : "");
  return h("section", { class: "member", "aria-label": `${endpointName(member.identity.endpoint)} 会话` },
    h("div", { class: "member-head" }, endpointChip(member.identity.endpoint), h("span", { class: "muted small", text: side === "left" ? "左侧" : "右侧" })),
    h("dl", { class: "facts compact" },
      fact("名称", `「${pair.title}」`),
      fact("项目", membershipText(project)),
      directory ? fact("目录", h("span", { class: "path", text: directory })) : null,
      fact("本机已保存", saved),
      ranges ? fact("已具备", `${number(member.confirmed_through)} / ${number(pair.logical_parts)} 个逻辑片段`) : null,
      ranges && member.carried_history_parts
        ? fact("迁移沿用", `${number(member.carried_history_parts)} 项；逻辑进度至 ${number(member.continuation_through)}（不是新回执）`)
        : null),
    project && project.kind === "project" && /^claude-folder\//.test(project.evidence || "")
      ? h("p", { class: "hint", text: "Claude 的项目名取自所选文件夹名。" }) : null,
    project && project.kind === "unknown" && project.issue ? h("p", { class: "hint", text: codeText(project.issue) }) : null,
    h("details", { class: "member-more" }, h("summary", { text: "详情" }),
      h("dl", { class: "facts compact" },
        fact("会话 ID", idTag(member.identity.session_id)),
        member.branch && member.branch !== "main" ? fact("分支", member.branch) : null,
        fact("采集边界", bytes(member.baseline_end))),
      h("p", { class: "hint", text: "“本机已保存”是本工具在本机保存的日志快照，用于浏览和同步；不表示对方已收到，也不会移动或改动原客户端里的对话。" }),
      ranges ? h("p", { class: "hint", text: "“已具备”包含这一端原有的内容和经原生读取回执核验送达的内容，不是本次收到了几段；具体回执见各批次。" }) : null));
}

function membersGrid(pair, options = {}) {
  const hints = options.hints || {};
  return h("div", { class: "members" },
    memberPanel(pair, "left", { ...options, hint: hints.left }),
    memberPanel(pair, "right", { ...options, hint: hints.right }));
}

function scopeText(pair) {
  const scope = pair.project_scope;
  if (!scope) return null;
  if (scope.kind === "projectless") return "两端都明确未归入项目";
  if (scope.kind === "project") return `同一项目：${scope.name}`;
  return null;
}

/*
 * First-pair suggestion, cached per pair+revision so polling never re-parses the archive.
 * It only fills the default choice; the decision still posts an explicit choice.
 */
function recommendationFor(pair) {
  const key = `${pair.pair_id}:${pair.revision}`;
  let entry = state.recommendations.get(key);
  if (!entry) {
    entry = { status: "loading" };
    state.recommendations.set(key, entry);
    api(`/v1/sync/pairs/${enc(pair.pair_id)}/recommendation?revision=${pair.revision}`)
      .then((data) => {
        entry.status = "ready";
        entry.data = data;
      })
      .catch((error) => {
        entry.status = "error";
        entry.error = error;
      })
      .finally(() => {
        if (ui.route !== "inbox") return;
        if (ui.busy || editing()) ui.deferredRender = true;
        else renderView();
      });
  }
  return entry;
}

const ADVICE_REASON = {
  // User decision (2026-10-05): with history on both sides nothing is preselected.
  both_histories_present: "两端都已有对话内容，系统不替你预选。可以参考两端最后一条记录的时间，自己选择补齐方向，或从现在开始。",
  history_unresolved: "有一端的历史含有尚未解析的部分，暂不给出建议。",
  project_unavailable: "项目归属未知或不匹配，暂不给出建议。",
};

function choiceTitle(choice, L, R) {
  return { full_to_left: `补齐到 ${L}`, full_to_right: `补齐到 ${R}`, from_boundaries: "从现在开始" }[choice] || choice;
}

function adviceText(data, L, R) {
  return {
    left_history_empty: `${L} 会话还没有普通内容，建议把 ${R} 的历史补齐到 ${L}。`,
    right_history_empty: `${R} 会话还没有普通内容，建议把 ${L} 的历史补齐到 ${R}。`,
    both_histories_empty: "两端都还没有普通内容，建议从现在开始同步。",
  }[data.reason] || "";
}

function adviceBox(advice, L, R) {
  if (advice.status === "loading") return h("p", { class: "hint", text: "正在读取系统建议…" });
  if (advice.status === "error") {
    return callout("warn", "读不到系统建议", `${explain(advice.error)} 可以在下方自己选择同步范围。`);
  }
  const data = advice.data;
  if (!data.suggested_choice) {
    if (data.reason === "both_histories_present") {
      return callout("info", "两端都有内容，请自己选择", ADVICE_REASON.both_histories_present);
    }
    return callout("info", "系统没有给出建议", `${ADVICE_REASON[data.reason] || codeText(data.reason)} 请在下方选择同步范围。`);
  }
  return h("div", { class: "advice" },
    h("div", { class: "advice-head" }, h("span", { class: "kind", text: "系统建议" }),
      h("strong", { text: choiceTitle(data.suggested_choice, L, R) })),
    h("p", { text: adviceText(data, L, R) }),
    h("p", { class: "hint", text: "直接确认即按此建议，也可以在下方改选。两端最后一条记录的时间仅供参考，不参与建议，也不作同步边界。" }));
}

function pairingCard(pair) {
  const key = `pair:${pair.pair_id}:${pair.revision}`;
  const form = formFor(key, { choice: null, acknowledged: false, manualOpen: null });
  const left = pair.members.left;
  const right = pair.members.right;
  const L = endpointName(left.identity.endpoint);
  const R = endpointName(right.identity.endpoint);
  const differ = pair.warnings.includes("project_directories_differ");
  const available = pair.project_confirmation_available;
  // Re-pairing after a retired binding: the user picks the range; no suggestion becomes the default,
  // not even an empty-history one. The advice is still read for the last-record times it carries.
  const repair = !!pair.successor_blocked || (pair.predecessor_pair_ids || []).length > 0 || retiredRelatives(pair).length > 0;
  const advice = available ? recommendationFor(pair) : null;
  const suggested = advice && advice.status === "ready" && !repair ? advice.data.suggested_choice : null;
  const hints = advice && advice.status === "ready" ? { left: advice.data.left, right: advice.data.right } : {};
  const card = h("article", { class: "card", id: `pair-${pair.pair_id}` },
    cardHead("配对请求", pair.title, badge("待你决定", "warn"), scopeText(pair)),
    h("p", { class: "lead", text: `${L} 和 ${R} 中有同名会话。确认后按所选范围同步；明确选择“不配对”后，不再为这一对会话提示。` }),
    membersGrid(pair, { hints }));
  const submit = button("确认配对", { tone: "primary", iconName: "check" });
  const effective = () => form.choice || suggested;
  const summary = h("p", { class: "hint" });
  // Unverifiable copies from a retired binding: no range may be confirmed until resolved.
  const blocked = !!pair.successor_blocked;
  const update = () => {
    const choice = effective();
    submit.disabled = !available || !choice || (differ && !form.acknowledged) || blocked;
    summary.textContent = available && choice && !blocked ? `确认后按「${choiceTitle(choice, L, R)}」建立配对。` : "";
  };
  const legacy = legacyById(pair.pair_id);
  if (legacy && legacy.pristine_proposal === false) {
    card.append(callout("danger", "这条提案的记录有矛盾",
      "它缺少桌面身份，记录里又有过决定或批次，所以按已绑定处理，正在拦下所有未配对的 Claude 会话。它无法确认；不再需要的话，请选择“不配对”。"));
  }
  if (repair) card.append(repairNotice(pair));
  if (blocked) card.append(successorBlock(pair));
  if (pair.issue) card.append(callout("danger", codeTitle(pair.issue), pair.issue_message || codeText(pair.issue)));
  if (!available) {
    card.append(callout("warn", "暂不能确认配对", "项目归属未知或两端不匹配。可以重新读取项目归属；不会用工作目录或手填值代替。",
      h("div", { class: "actions" }, button("重新读取项目归属", {
        size: "small", iconName: "refresh",
        onClick: () => act(card, () => api(`/v1/sync/pairs/${enc(pair.pair_id)}/refresh-projects`, { method: "POST" }),
          { success: "已重新读取项目归属。" }),
      }))));
  }
  if (pair.warnings.includes("project_directories_unknown")) {
    card.append(callout("warn", "有一端的项目目录未知", "两端项目名相同，但无法核对目录是否一致。"));
  }
  if (differ) {
    card.append(callout("warn", "同名项目的目录不同", h("dl", { class: "facts compact" },
      fact(L, h("span", { class: "path", text: displayDirectory(left.client_project) || "未知" })),
      fact(R, h("span", { class: "path", text: displayDirectory(right.client_project) || "未知" }))),
    checkLine("我已核对，这两个目录属于同一个项目", form.acknowledged, (value) => {
      form.acknowledged = value;
      update();
    })));
  }
  if (advice && !repair) card.append(adviceBox(advice, L, R));
  const tag = (choice) => (choice === suggested ? "（系统建议）" : "");
  const choices = choiceGroup("选择同步范围", key, [
    ["full_to_left", `补齐到 ${L}${tag("full_to_left")}`, `${L} 会话接收 ${R} 会话的完整历史（本机已保存 ${number(right.baseline_parts)} 个普通片段）。${L} 已有的内容保留。`],
    ["full_to_right", `补齐到 ${R}${tag("full_to_right")}`, `${R} 会话接收 ${L} 会话的完整历史（本机已保存 ${number(left.baseline_parts)} 个普通片段）。${R} 已有的内容保留。`],
    ["from_boundaries", `从现在开始${tag("from_boundaries")}`, "两端都只同步此后的新内容。已有历史各自保留，不会标记为对方已收到。"],
  ], effective(), (value) => {
    form.choice = value;
    update();
  }, !available);
  // Open by itself when there is nothing to follow; a suggestion keeps manual choice one click away.
  const settled = repair || (advice && advice.status !== "loading");
  const open = form.manualOpen ?? (available && settled && !suggested);
  const fold = h("details", { class: "fold", open },
    h("summary", { text: "修改同步范围（首次配对可以自己选择）" }), h("div", { class: "fold-body" }, choices));
  fold.addEventListener("toggle", () => {
    form.manualOpen = fold.open;
  });
  card.append(fold);
  submit.addEventListener("click", () => act(card, () => api(`/v1/sync/pairs/${enc(pair.pair_id)}/decision`, {
    method: "POST",
    body: { revision: pair.revision, choice: effective(), directory_difference_acknowledged: differ && form.acknowledged },
  }), { success: "配对已确认。回到原会话重新提交即可继续；面板不会替你提交消息。" }));
  const actions = h("div", { class: "actions" }, submit);
  actions.append(button("不配对", {
    onClick: () => confirmInline(actions, "选择“不配对”后，这一对会话不会建立同步，以后也不再为它们提示。", "确定不配对",
      () => act(card, () => api(`/v1/sync/pairs/${enc(pair.pair_id)}/decision`, {
        method: "POST", body: { revision: pair.revision, choice: "reject" },
      }), { success: "已记录“不配对”。不会再为这一对会话提示。" })),
  }));
  update();
  card.append(actions, summary,
    h("p", { class: "hint", text: "关闭页面或暂不选择，请求仍然保留；下次在原会话提交时会再次提示。" }),
    metaLine([["配对", pair.pair_id], ["版本", pair.revision]]));
  return card;
}

/* Re-pairing after a retired binding: the range is the user's choice, both risks stated. */
function repairNotice(pair) {
  const carried = (pair.predecessor_pair_ids || []).length > 0;
  return callout("warn", "这两端以前配对过",
    h("div", null,
      h("p", { text: "旧配对已解除。系统不会替你选择范围，也不会把旧配对的回执算作这次收到的内容。请按需要自己选择：" }),
      h("ul", null, RANGE_WARNINGS.map((code) => h("li", { text: RANGE_WARNING[code] }))),
      carried ? h("p", { class: "hint", text: "两端的来源与旧配对一致：旧配对中能核验的读取副本会继续排除，不会重复带回，但也不计作新的接收回执。" }) : null));
}

function successorIssues(pair) {
  const key = `${pair.pair_id}:${pair.revision}`;
  let entry = state.successors.get(key);
  if (!entry) {
    entry = { status: "loading" };
    state.successors.set(key, entry);
    api(`/v1/legacy/successors/${enc(pair.pair_id)}?start=0&limit=100`)
      .then((data) => {
        entry.status = "ready";
        entry.data = data;
      })
      .catch((error) => {
        entry.status = "error";
        entry.error = error;
      })
      .finally(() => {
        if (ui.route !== "inbox") return;
        if (ui.busy || editing()) ui.deferredRender = true;
        else renderView();
      });
  }
  return entry;
}

function successorBlock(pair) {
  const entry = successorIssues(pair);
  const body = [h("p", { text: `${codeText("legacy_copy_unresolved")} 可以选择“不配对”，或先保留请求。` })];
  if (entry.status === "loading") body.push(h("p", { class: "hint", text: "正在读取问题位置…" }));
  else if (entry.status === "error") body.push(h("p", { class: "hint", text: explain(entry.error) }));
  else {
    const data = entry.data;
    const head = h("tr", null, ["端", "快照", "记录位置", "原因"].map((title) => h("th", { text: title })));
    const rows = data.items.map((item) => h("tr", null,
      h("td", null, endpointChip(item.endpoint)),
      h("td", null, idTag(item.snapshot)),
      h("td", null, idTag(item.origin)),
      h("td", { class: "wrap", text: codeTitle(item.code) })));
    body.push(h("div", { class: "table-wrap" }, h("table", null, h("thead", null, head), h("tbody", null, rows))));
    if (data.total > data.items.length) body.push(h("p", { class: "hint", text: `共 ${number(data.total)} 处，只列出前 ${data.items.length} 处。` }));
    body.push(h("p", { class: "hint", text: "这里只列位置标识，不含正文或路径。" }));
  }
  return callout("danger", "暂不能确认：旧读取副本无法核验", h("div", null, body));
}

/* ---------- Legacy bindings ---------- */

function legacyFacts(item) {
  const [assoc, , assocDetail] = LEGACY_ASSOCIATION[item.association_status] || [codeTitle(item.association_status), "plain", codeText(item.association_status)];
  return h("dl", { class: "facts compact" },
    fact("名称", `「${item.recorded_title}」（建立时保存的名称）`),
    item.members.map((member) => fact(`${endpointName(member.endpoint)} 会话`, idTag(member.session_id))),
    item.state === "retired" || item.unloaded ? null : fact("桌面身份", h("span", null, assoc, h("span", { class: "hint", text: ` ${assocDetail}` }))),
    item.desktop_id ? fact("Claude 桌面任务", idTag(item.desktop_id)) : null,
    fact("最后同步", "未记录（旧版本没有可靠的同步时间）"),
    item.retirement ? fact("解除时间", when(item.retirement.retired_at)) : null);
}

/* Posts both displayed versions; the service rejects a stale binding or guard. */
function retireAction(item, host, scope, after = null) {
  return button("解除旧配对", {
    tone: "danger", size: host === scope ? "small" : "",
    onClick: () => confirmInline(host,
      "解除后：停止这条旧配对，并作废它未完成的批次；原有范围、批次原文和回执都保留，不会恢复同步，也不会生成新回执。以后这两端再出现配对请求时，需要你重新选择同步范围。",
      "确定解除",
      async () => {
        const ok = await act(scope, () => api(`/v1/legacy/pairs/${enc(item.pair_id)}/retire`, {
          method: "POST", body: { revision: item.revision, guard_revision: item.guard_revision },
        }), { success: "旧配对已解除，历史与回执都保留。回到原会话重新提交即可。" });
        if (after) after(ok);
      }),
  });
}

function reverifyButton(scope) {
  return button("重新核验身份", {
    size: "small", iconName: "refresh",
    onClick: (event) => act(scope || event.currentTarget.parentElement, () => api("/v1/legacy/refresh", { method: "POST" }),
      { success: "已按客户端记录重新核验。结果只用来判断拦截，不会恢复旧配对的同步。" }),
  });
}

const UNLOADED_NOTE = "还没读到这条旧配对的详情（列表很长或刚有变化），刷新后再处理。在此之前它仍按旧配对对待，不会当作可同步的配对。";

function legacyCard(item) {
  const [impact, tone] = item.unloaded ? ["旧配对", "warn"] : LEGACY_IMPACT[item.impact] || [item.impact, "plain"];
  const lead = item.unloaded ? UNLOADED_NOTE
    : item.impact === "members_only"
      ? "这条配对建立于旧版本，没有记录桌面身份。现在已按客户端记录确定它的桌面任务，所以只拦它自己的两个会话，以及同一桌面任务换出的新日志；其他会话不受影响。它本身已不能继续同步。"
      : "这条配对建立于旧版本，没有记录桌面身份。本工具无法排除某个新会话正是它换出的新日志，所以正在拦下所有未配对的 Claude 会话。它本身也已不能继续同步。";
  const card = h("article", { class: "card", id: `legacy-${item.pair_id}` },
    cardHead("旧配对", item.recorded_title, badge(impact, tone), "升级前建立，缺少桌面身份"),
    h("p", { class: "lead", text: lead }),
    legacyFacts(item));
  const actions = h("div", { class: "actions" });
  if (item.can_retire) actions.append(retireAction(item, actions, card));
  actions.append(reverifyButton(card));
  card.append(actions,
    h("p", { class: "hint", text: "不再需要这条旧配对，就解除它；解除后历史保留，可以重新配对。“重新核验身份”只按客户端记录确定它属于哪个桌面任务，用来缩小拦截范围，不会恢复同步。" }),
    metaLine([["配对", item.pair_id], ["版本", item.revision], item.unloaded ? null : ["守卫版本", item.guard_revision]]));
  return card;
}

function legacyRow(item, after = null) {
  const [impact, tone] = item.state === "retired" ? ["已解除", "plain"]
    : item.unloaded ? ["旧配对", "warn"] : LEGACY_IMPACT[item.impact] || [item.impact, "plain"];
  const note = item.state === "retired"
    ? `已于 ${when(item.retirement && item.retirement.retired_at)} 解除，历史与回执保留。`
    : item.unloaded ? UNLOADED_NOTE
    : item.state === "proposed"
      ? item.pristine_proposal
        ? "尚未确认的提案：只在它自己的会话提交时提示，不影响其他会话。请在“待处理”中处理。"
        : "提案的记录有矛盾，按已绑定处理。它无法确认；不再需要的话，请在“待处理”中选择“不配对”。"
      : (LEGACY_ASSOCIATION[item.association_status] || ["", "", codeText(item.association_status)])[2];
  const row = h("li", { class: "row" },
    h("div", { class: "row-main" },
      h("div", { class: "row-title" }, badge(impact, tone), h("strong", { text: `「${item.recorded_title}」` }),
        item.members.map((member) => endpointChip(member.endpoint))),
      h("div", { class: "row-sub", text: note })));
  if (item.can_retire) row.append(retireAction(item, row, row, after));
  else if (item.state === "proposed") row.append(h("a", { class: "btn secondary small", href: "#/inbox" }, "到待处理"));
  return row;
}

/* The pair list captured by one blocked submission; rows show the current state. */
async function showLegacyCheck(checkId, start = 0) {
  const dialog = byId("dialog");
  const body = byId("dialog-body");
  byId("dialog-title").textContent = "拦下这次提交的旧配对";
  body.replaceChildren(h("p", { class: "muted", text: "正在读取…" }));
  if (!dialog.open) dialog.showModal();
  // After a retirement, re-read only if the user is still looking at this dialog.
  const reload = () => {
    if (dialog.open) showLegacyCheck(checkId, start);
  };
  let data;
  try {
    data = await api(`/v1/legacy/checks/${enc(checkId)}?start=${start}&limit=20`);
  } catch (error) {
    const fallback = openLegacy();
    setChildren(body,
      callout("warn", "读取未完成", error.code === "not_found"
        ? "这次的阻断记录已不在保留范围内：服务只保留每个入口最近一次、最多 64 份记录，重启后清空。下面是当前所有未解除的旧配对。"
        : explain(error)),
      error.code === "not_found" && fallback.length
        ? h("ul", { class: "rows" }, fallback.map((item) => legacyRow(item, reload))) : null);
    return;
  }
  const pager = h("div", { class: "actions" },
    start > 0 ? button("上一页", { size: "small", onClick: () => showLegacyCheck(checkId, Math.max(0, start - 20)) }) : null,
    data.next_start !== null ? button("下一页", { size: "small", onClick: () => showLegacyCheck(checkId, data.next_start) }) : null);
  setChildren(body,
    h("p", { class: "hint", text: `入口 ${data.scope_id} · ${when(data.observed_at)} · 共 ${number(data.total)} 条。名单是那次判定时的，每一行的状态是现在的。` }),
    h("ul", { class: "rows" }, data.items.map((item) => legacyRow(item, reload))),
    pager.childNodes.length ? pager : null,
    h("p", { class: "hint", text: "解除后，回到原会话重新提交即可；解除不会恢复同步，也不会生成回执。" }));
}

function batchCard(delivery) {
  const pair = pairById(delivery.pair_id);
  const target = endpointName(delivery.target.endpoint);
  const peer = pair ? pair.members[delivery.side === "left" ? "right" : "left"] : null;
  const other = peer ? endpointName(peer.identity.endpoint) : "另一端";
  const [label, tone] = DELIVERY_STATUS[delivery.status] || [delivery.status, "plain"];
  const card = h("article", { class: "card", id: `delivery-${delivery.delivery_id}` },
    cardHead("接收批次", pair ? pair.title : `配对 ${shortId(delivery.pair_id)}`, badge(label, tone)),
    h("p", { class: "lead", text: BATCH_LEAD[delivery.status] ? BATCH_LEAD[delivery.status](target) : `批次状态：${delivery.status}` }),
    h("dl", { class: "facts" },
      fact("接收会话", [endpointChip(delivery.target.endpoint), " ", idTag(delivery.target.session_id)]),
      fact("正文", `${bytes(delivery.body.size)} · ${number(delivery.chunk_count)} 个分块`),
      fact("已核验接收", `${bytes(receivedBytes(delivery.received))} / ${bytes(delivery.body.size)}`),
      delivery.exclusion_count ? fact("未随批次发送", `${number(delivery.exclusion_count)} 项（例如本工具的控制记录、已核验的读取副本、配置或思考内容、确认范围以外的记录）`) : null,
      fact("剩余容量", delivery.capacity === "unknown" ? "无法可靠估计" : delivery.capacity)));
  (delivery.warnings || []).forEach((code, index) => {
    const title = codeTitle(code);
    card.append(callout("warn", title === "已拦下" ? "提示" : title,
      (delivery.warning_messages && delivery.warning_messages[index]) || codeText(code)));
  });
  card.append(callout("info", `${other} 端暂时也会被拦下`,
    `本批次完成接收并核验之前，${other} 会话的新提交会因“对端批次未完成”被拦下。暂停本批次不会解除这项拦截；如需暂时不同步，请用离线暂停命令停用入口（见“服务”页）。`));
  if (ACTIONABLE_BATCH.has(delivery.status)) {
    const decide = (choice, success) => act(card, () => api(`/v1/sync/deliveries/${enc(delivery.delivery_id)}/decision`, {
      method: "POST", body: { revision: delivery.revision, choice },
    }), { success });
    card.append(h("div", { class: "actions" },
      button("使用引用，按需读取", {
        tone: "primary",
        onClick: () => decide("references", "已选择使用引用。下次在接收会话提交消息时，模型会按通知逐块读取；接收以原生读取证据核对。"),
      }),
      delivery.status === "blocked" ? null : button("暂停本批次", {
        iconName: "pause",
        onClick: () => decide("pause", "本批次已暂停。两端的新提交仍会被拦下，直到你改选“使用引用”。"),
      })),
    h("p", { class: "hint", text: "引用方式保留全文入口，由接收会话按需读取；不表示全文已进入当前窗口。结果未知时，重复读取可能产生重复输出。" }));
  }
  card.append(receiptsFold(delivery), metaLine([["批次", delivery.delivery_id], ["版本", delivery.revision]]));
  return card;
}

function receiptsFold(delivery) {
  const key = `receipts:${delivery.delivery_id}`;
  const form = formFor(key, { open: false });
  const body = h("div", { class: "fold-body" });
  const fold = h("details", { class: "fold", open: form.open },
    h("summary", { text: "原生读取证据" }), body);
  const fill = () => {
    const cached = state.receipts.get(delivery.delivery_id);
    if (!cached) {
      body.replaceChildren(h("p", { class: "muted", text: "正在读取…" }));
      return;
    }
    if (cached.error) {
      body.replaceChildren(h("p", { class: "muted", text: explain(cached.error) }));
      return;
    }
    if (!cached.receipts.length) {
      body.replaceChildren(h("p", { class: "muted", text: "还没有原生读取证据。只有目标会话自身日志中精确的原生读取才计为接收。" }));
      return;
    }
    setChildren(body, h("div", { class: "table-wrap" }, h("table", null,
      h("thead", null, h("tr", null, ["分块", "字节范围", "原生调用", "类型"].map((title) => h("th", { text: title })))),
      h("tbody", null, cached.receipts.map((receipt) => h("tr", null,
        h("td", { text: `#${receipt.chunk_index}` }),
        h("td", { text: `${number(receipt.span.start)}–${number(receipt.span.end)}` }),
        h("td", null, idTag(receipt.call_id)),
        h("td", { text: receipt.kind })))))),
    cached.total > cached.receipts.length ? h("p", { class: "hint", text: `共 ${number(cached.total)} 条，显示前 ${cached.receipts.length} 条。` }) : null);
  };
  const load = async () => {
    try {
      state.receipts.set(delivery.delivery_id, await api(`/v1/sync/deliveries/${enc(delivery.delivery_id)}/receipts?start=0&limit=50`));
    } catch (error) {
      state.receipts.set(delivery.delivery_id, { error });
    }
    if (fold.isConnected) fill();
  };
  // Only user toggles reload; a fold re-rendered open loads once below.
  fold.addEventListener("toggle", () => {
    if (fold.open === form.open) return;
    form.open = fold.open;
    if (fold.open) {
      fill();
      load();
    }
  });
  if (form.open) {
    fill();
    load();
  }
  return fold;
}

function recoveryCard(pair) {
  const plans = state.recoveries.get(pair.pair_id);
  const now = Date.now() / 1000;
  const live = (plans || []).filter((plan) => plan.state === "proposed" && plan.expires_at > now);
  const card = h("article", { class: "card", id: `recovery-${pair.pair_id}` },
    cardHead("日志实例迁移", pair.title, badge("同步已暂停", "danger"), scopeText(pair)),
    h("p", { class: "lead", text: "Claude 桌面任务对应的日志实例已变化（例如客户端重启后改写到新日志）。同步已暂停；旧绑定、批次和回执都保留。是否改用新日志由你决定。" }));
  if (plans === null) {
    card.append(callout("warn", "迁移不可用", "当前服务没有启用日志实例迁移。配对保持暂停。"));
    return card;
  }
  if (live.length) {
    for (const plan of live) card.append(recoveryPlan(pair, plan));
  } else {
    card.append(h("p", { text: "还没有有效的迁移预览。生成预览会冻结旧日志、新日志和另一端的快照，5 分钟内有效，之后由你选择采用或取消。" }),
      h("p", { class: "hint", text: "生成预览需要新日志的身份核验。若提示需要身份核验，请先在新的 Claude 会话中提交一次消息（会被拦下并保存原话），再回来生成。" }),
      h("div", { class: "actions" }, button("生成迁移预览", {
        tone: "primary",
        onClick: () => act(card, () => api(`/v1/sync/pairs/${enc(pair.pair_id)}/recovery`, { method: "POST" }),
          { success: "迁移预览已生成，请核对后选择。" }),
      })));
  }
  const past = (plans || []).filter((plan) => !live.includes(plan));
  if (past.length) card.append(recoveryHistory(past));
  card.append(metaLine([["配对", pair.pair_id], ["版本", pair.revision]]));
  return card;
}

function recoveryPlan(pair, plan) {
  const key = `recovery:${plan.recovery_id}:${plan.revision}`;
  const form = formFor(key, { history: null, order: null, acknowledged: false });
  const L = endpointName(pair.members.left.identity.endpoint);
  const R = endpointName(pair.members.right.identity.endpoint);
  const wrap = h("section", { class: "subcard" },
    h("div", { class: "subcard-head" }, h("h4", { text: "迁移预览" }),
      h("span", { class: "badge warn", dataset: { expires: String(plan.expires_at) }, text: countdown(plan.expires_at) })),
    h("dl", { class: "facts" },
      fact("迁移的一端", endpointName(plan.old_target.endpoint)),
      fact("原日志", idTag(plan.old_target.session_id)),
      fact("新日志", idTag(plan.new_target.session_id)),
      fact("已对应的记录", `${number(plan.mapped_origins)} 条`),
      fact("旧的未决批次", plan.pending_deliveries.length
        ? `${plan.pending_deliveries.length} 个（采用后标为已替代，正文与范围保留）` : "无"),
      fact("可沿用的已确认历史", plan.eligible_history.length
        ? `${number(plan.eligible_history.length)} 项 · ${bytes(plan.eligible_history_bytes)}` : "无"),
      fact("继承差异", plan.difference_count ? `${number(plan.difference_count)} 处` : "无")));
  if (plan.blocked_reason === "inheritance_unresolved") {
    wrap.append(callout("danger", "仅预览差异，不能采用",
      "新日志中有记录与旧日志的原生记录 ID 相同、内容却不同（已观察到的 Claude 重启后重录就是这种形态）。对应规则尚未商定，不能按时间或相似度跳过。差异和原文都已保留；可以取消迁移，配对保持暂停。"));
  } else if (plan.blocked_reason === "stale_decision") {
    wrap.append(callout("warn", "预览格式已过期", "这是旧格式的迁移预览，不能采用。请取消后重新生成预览。"));
  } else if (plan.blocked_reason) {
    wrap.append(callout("warn", "暂不能采用", codeText(plan.blocked_reason)));
  }
  if (plan.difference_count) wrap.append(differencesFold(plan));
  const actions = h("div", { class: "actions" });
  if (plan.can_adopt) {
    const adopt = button("采用新日志", { tone: "primary", iconName: "check" });
    const update = () => {
      adopt.disabled = (plan.eligible_history.length > 0 && !form.history)
        || (plan.order_required && !form.order)
        || (plan.pending_deliveries.length > 0 && !form.acknowledged);
    };
    if (plan.eligible_history.length) {
      wrap.append(choiceGroup("旧实例已确认的历史怎么处理", `${key}:history`, [
        ["replay", "让新日志重新接收", "这些内容会重新发往新日志，需要新实例重新读取并核验。"],
        ["carry_confirmed", "沿用旧实例的已确认范围", "不重新发送，也不生成新回执；只记为你选择沿用，不表示新实例已经读过。"],
      ], form.history, (value) => {
        form.history = value;
        update();
      }));
    }
    if (plan.order_required) {
      wrap.append(choiceGroup("两端都有新增内容，选择先后顺序", `${key}:order`, [
        ["left_first", `${L} 的新增在前`, ""],
        ["right_first", `${R} 的新增在前`, ""],
      ], form.order, (value) => {
        form.order = value;
        update();
      }));
    }
    if (plan.pending_deliveries.length) {
      wrap.append(checkLine("我了解：旧的未决批次会标为已替代；若它曾被读取一部分，新日志可能重复读取。", form.acknowledged, (value) => {
        form.acknowledged = value;
        update();
      }));
    }
    adopt.addEventListener("click", () => act(wrap, () => api(`/v1/sync/recoveries/${enc(plan.recovery_id)}/decision`, {
      method: "POST",
      body: {
        revision: plan.revision,
        choice: "adopt_log",
        acknowledge_unresolved: plan.pending_deliveries.length > 0 && form.acknowledged,
        order: plan.order_required ? form.order : null,
        history_choice: plan.eligible_history.length ? form.history : null,
      },
    }), { success: "已改用新日志。旧日志尾部和回执保留；回到原会话重新提交即可继续。" }));
    update();
    actions.append(adopt);
  }
  actions.append(button("取消迁移", {
    onClick: () => act(wrap, () => api(`/v1/sync/recoveries/${enc(plan.recovery_id)}/decision`, {
      method: "POST", body: { revision: plan.revision, choice: "cancel" },
    }), { success: "已取消迁移，配对保持暂停。" }),
  }));
  wrap.append(actions,
    h("p", { class: "hint", text: "关闭页面不作选择；预览过期后需要重新生成。" }),
    metaLine([["迁移", plan.recovery_id], ["版本", plan.revision]]));
  return wrap;
}

function differencesFold(plan) {
  const key = `${plan.recovery_id}:${plan.revision}`;
  const form = formFor(`diff:${key}`, { open: false });
  if (!state.differences.has(key)) {
    state.differences.set(key, { items: plan.difference_preview.slice(), next: plan.next_difference_start, loading: false });
  }
  const cache = state.differences.get(key);
  const list = h("ol", { class: "diff-list" }, cache.items.map(differenceRow));
  const body = h("div", { class: "fold-body" },
    h("p", { class: "hint", text: "每一处都是旧、新日志中同一原生记录 ID 的不同内容。字段名来自原始记录；原文可按指针查看。" }),
    list);
  if (cache.next !== null && cache.next !== undefined) {
    const more = button(`加载更多（已显示 ${cache.items.length} / ${number(plan.difference_count)}）`, { size: "small" });
    more.addEventListener("click", async () => {
      more.disabled = true;
      try {
        const page = await api(`/v1/sync/recoveries/${enc(plan.recovery_id)}/differences?start=${cache.next}&limit=50`);
        if (page.revision !== plan.revision) throw new ApiError("stale_decision");
        cache.items.push(...page.items);
        cache.next = page.next_start;
      } catch (error) {
        reportError(error);
      }
      renderView();
    });
    body.append(h("div", { class: "load-more" }, more));
  }
  const fold = h("details", { class: "fold", open: form.open }, h("summary", { text: `继承差异（${number(plan.difference_count)} 处）` }), body);
  fold.addEventListener("toggle", () => {
    form.open = fold.open;
  });
  return fold;
}

function differenceRow(item) {
  return h("li", { class: "diff" },
    h("div", { class: "diff-head" },
      h("span", { text: `旧记录 #${item.old.ordinal}` }), icon("arrow"), h("span", { text: `新记录 #${item.new.ordinal}` }),
      item.ambiguous_identity ? badge("身份有歧义", "danger") : null,
      h("span", { class: "diff-actions" },
        button("旧原文", { size: "small", onClick: () => showRecord(item.old, "旧日志原文") }),
        button("新原文", { size: "small", onClick: () => showRecord(item.new, "新日志原文") }))),
    fieldChips("内容变动", item.changed_fields),
    fieldChips("新增字段", item.added_fields),
    fieldChips("删除字段", item.removed_fields));
}

function recoveryHistory(plans) {
  const labels = { accepted: ["已采用", "ok"], cancelled: ["已取消", "plain"], proposed: ["已过期", "plain"] };
  return h("details", { class: "fold" }, h("summary", { text: `迁移记录（${plans.length}）` }),
    h("div", { class: "fold-body" }, h("ul", { class: "rows" }, plans.map((plan) => {
      const [label, tone] = labels[plan.state] || [plan.state, "plain"];
      return h("li", { class: "row" },
        h("div", { class: "row-main" },
          h("div", { class: "row-title" }, badge(label, tone), h("span", { text: `${endpointName(plan.old_target.endpoint)} 日志` })),
          h("div", { class: "row-sub" }, "原 ", idTag(plan.old_target.session_id), " → 新 ", idTag(plan.new_target.session_id),
            plan.history_choice ? ` · 历史：${plan.history_choice === "carry_confirmed" ? "沿用" : "重新接收"}` : "",
            plan.difference_count ? ` · 差异 ${number(plan.difference_count)} 处` : "")),
        plan.state === "proposed" ? h("span", { class: "hint", text: `已于 ${when(plan.expires_at)} 过期` }) : null);
    }))));
}

function issueCard(pair) {
  return h("article", { class: "card", id: `issue-${pair.pair_id}` },
    cardHead("配对需要核对", pair.title, badge("已暂停", "danger"), scopeText(pair)),
    callout("danger", codeTitle(pair.issue), pair.issue_message || codeText(pair.issue)),
    h("p", { class: "hint", text: "面板不会自动改绑或放宽核对；请先在客户端核对两个会话，再回到原会话重新提交。" }),
    metaLine([["配对", pair.pair_id], ["版本", pair.revision]]));
}

function orderCard(pairId) {
  const pair = pairById(pairId);
  if (!pair) return null;
  const L = endpointName(pair.members.left.identity.endpoint);
  const R = endpointName(pair.members.right.identity.endpoint);
  const card = h("article", { class: "card", id: `order-${pairId}` });
  const block = orderBlock(pairId);
  if (!orderPending(pairId)) {
    card.append(cardHead("接续顺序", pair.title, badge("已选择", "ok")),
      h("p", { text: "顺序已保存。回到原会话重新提交即可继续；面板不会替你提交消息。" }));
    return card;
  }
  card.append(cardHead("接续顺序", pair.title, badge("待你决定", "warn"), scopeText(pair)),
    h("p", { class: "lead", text: "两端在上次同步后都有新工作，需要决定两边新增内容进入共享时间线的先后顺序。这只决定顺序：不生成回执，也不替你提交消息。" }));
  let preview = state.orders.get(pairId);
  // A preview frozen at an older pair version can no longer be decided; read it again.
  if (preview && preview.revision !== pair.revision) {
    state.orders.delete(pairId);
    preview = undefined;
  }
  if (!preview) {
    card.append(h("div", { class: "actions" }, button("读取两端新增", {
      tone: "primary",
      onClick: () => act(card, async () => {
        state.orders.set(pairId, await api(`/v1/sync/pairs/${enc(pairId)}/order-preview`, { method: "POST" }));
      }),
    })), h("p", { class: "hint", text: "读取只冻结两端快照和新增记录指针，不改变接收区间。" }));
    return card;
  }
  card.append(h("div", { class: "members" }, newWorkPanel(L, preview.left_new), newWorkPanel(R, preview.right_new)));
  if (!preview.left_new.length || !preview.right_new.length) {
    card.append(callout("info", "目前不需要选择顺序", "现在只有一端有新增内容（或两端都没有）。可以直接回到原会话继续。"));
    return card;
  }
  const key = `order:${pairId}:${preview.revision}:${preview.left_snapshot}:${preview.right_snapshot}`;
  const form = formFor(key, { choice: null });
  const submit = button("确认顺序", { tone: "primary", iconName: "check", disabled: !form.choice });
  card.append(choiceGroup("先接哪一端的新增", key, [
    ["left_first", `${L} 的新增在前`, `${L} 的 ${preview.left_new.length} 条在前，随后是 ${R} 的 ${preview.right_new.length} 条。`],
    ["right_first", `${R} 的新增在前`, `${R} 的 ${preview.right_new.length} 条在前，随后是 ${L} 的 ${preview.left_new.length} 条。`],
  ], form.choice, (value) => {
    form.choice = value;
    submit.disabled = false;
  }));
  submit.addEventListener("click", () => act(card, async () => {
    await api(`/v1/sync/pairs/${enc(pairId)}/order-decision`, {
      method: "POST",
      body: { revision: preview.revision, left_snapshot: preview.left_snapshot, right_snapshot: preview.right_snapshot, choice: form.choice },
    });
    state.orders.delete(pairId);
    ui.ordersDone.set(pairId, { subject: block ? (block.subject_revision ?? null) : null });
  }, { success: "顺序已保存。回到原会话重新提交即可继续。" }));
  card.append(h("div", { class: "actions" }, submit, button("重新读取", {
    onClick: () => {
      state.orders.delete(pairId);
      renderView();
    },
  })), metaLine([["配对", pairId], ["版本", preview.revision]]));
  return card;
}

function newWorkPanel(name, items) {
  const kinds = {};
  for (const item of items) kinds[item.kind] = (kinds[item.kind] || 0) + 1;
  return h("section", { class: "member" },
    h("div", { class: "member-head" }, h("strong", { text: `${name} 新增` }), badge(`${items.length} 条`, items.length ? "info" : "plain")),
    items.length
      ? h("div", { class: "fields" }, Object.entries(kinds).map(([kind, count]) => h("span", { class: "chip", text: `${KIND_LABEL[kind] || kind} ${count}` })))
      : h("p", { class: "hint", text: "没有新增内容。" }));
}

function diagnosticCard(request) {
  const card = h("article", { class: "card", id: `request-${request.request_id}` },
    cardHead("诊断确认", request.title, badge("待你决定", "warn")),
    h("p", { class: "detail", text: request.detail }));
  const decide = (choice) => act(card, () => api(`/v1/requests/${enc(request.request_id)}/decision`, {
    method: "POST", body: { revision: request.revision, choice },
  }), { success: "选择已保存。这不会自动提交原客户端中的消息。" });
  card.append(h("div", { class: "actions" },
    button("确认", { tone: "primary", iconName: "check", onClick: () => decide("confirm") }),
    button("不采用", { onClick: () => decide("dismiss") })),
  h("p", { class: "hint", text: "这是本机服务的合成检查请求，不会建立真实配对。" }),
  metaLine([["请求", request.request_id], ["版本", request.revision]]));
  return card;
}

/* ---------- Pairs ---------- */

function pairLabels(pair) {
  if (pair.state === "proposed") return ["待确认", "warn"];
  if (pair.state === "rejected") return ["不配对", "plain"];
  if (pair.state === "retired") return ["已解除", "plain"];
  if (pair.state === "active" && legacyFor(pair)) return ["旧配对，不能同步", "danger"];
  if (pair.issue) return ["已暂停", "danger"];
  if (pair.state === "active") return ["已生效", "ok"];
  return [pair.state, "plain"];
}

function modeText(pair) {
  const L = endpointName(pair.members.left.identity.endpoint);
  const R = endpointName(pair.members.right.identity.endpoint);
  return {
    full_to_left: `${L} 补齐 ${R} 的历史`,
    full_to_right: `${R} 补齐 ${L} 的历史`,
    from_boundaries: "从确认时开始同步",
    reject: "已选择不配对",
  }[pair.mode] || null;
}

function viewPairs() {
  const page = h("div", { class: "page" },
    pageHead("配对", "已提出、已生效和已排除的配对。确认进度按逻辑片段计算，只认原生读取回执；迁移沿用的历史不计为新回执。", refreshButton()));
  const banner = connectionBanner();
  if (banner) page.append(banner);
  if (!state.loaded) return page;
  if (!state.status.sync_controls_available) {
    page.append(emptyState("当前服务没有启用同步", "配对与同步功能不可用。"));
    return page;
  }
  const legacy = legacySection();
  if (legacy) page.append(legacy);
  const rank = { proposed: 0, active: 1, retired: 2, rejected: 3 };
  const pairs = [...state.pairs].sort((a, b) => (rank[a.state] ?? 4) - (rank[b.state] ?? 4)
    || Number(!!b.issue) - Number(!!a.issue) || String(a.title).localeCompare(String(b.title), "zh-CN"));
  if (!pairs.length) {
    page.append(emptyState("还没有配对", "两端出现同项目（或都无项目）的同名会话并提交消息时，会自动提出配对请求；也可以在“来源”页读取同名候选后提出。"));
  } else {
    page.append(h("div", { class: "stack" }, pairs.map(pairOverview)));
  }
  return page;
}

function pairOverview(pair) {
  const [label, tone] = pairLabels(pair);
  const card = h("article", { class: "card", id: `pairs-${pair.pair_id}` },
    cardHead(modeText(pair) || "配对", pair.title, badge(label, tone), scopeText(pair)));
  if (pair.state === "proposed") {
    card.append(callout("warn", "等待你决定", "这一对还没有生效。", h("div", { class: "actions" },
      h("a", { class: "btn secondary small", href: "#/inbox" }, "到待处理中选择"))));
  }
  if (pair.state === "retired") {
    card.append(callout("info", "旧配对已解除",
      `${pair.retirement ? `${when(pair.retirement.retired_at)} 解除。` : ""}原有范围、批次原文和回执都保留，不再投递正文，也不再推进接收；它的未完成批次已作废。`));
  }
  const legacy = pair.state === "active" ? legacyFor(pair) : null;
  if (legacy) {
    card.append(callout("danger", "缺少桌面身份的旧配对",
      "它建立于旧版本，已不能继续同步，并会拦下相关的 Claude 会话。不再需要的话请解除；解除后历史保留，可以重新配对。",
      h("div", { class: "actions" }, h("a", { class: "btn secondary small", href: "#/inbox" }, "到待处理中解除"))));
  }
  if (pair.issue && pair.state !== "retired") {
    card.append(callout("danger", codeTitle(pair.issue), pair.issue_message || codeText(pair.issue),
      pair.issue === "runtime_identity_changed"
        ? h("div", { class: "actions" }, h("a", { class: "btn secondary small", href: "#/inbox" }, "到待处理中处理迁移")) : null));
  }
  card.append(membersGrid(pair, { ranges: pair.state === "active" }));
  if (pair.state === "active") {
    card.append(h("p", { class: "hint", text: `共享时间线共 ${number(pair.logical_parts)} 个逻辑片段。“已具备”包含该端原有的内容和经原生读取回执核验送达的内容，不是本次收到了几段；回执见各批次。当前窗口内容未知。` }));
  }
  const open = (state.syncRequests.capacity || []).filter((d) => d.pair_id === pair.pair_id && !TERMINAL_BATCH.has(d.status));
  if (open.length) {
    card.append(h("ul", { class: "rows" }, open.map((d) => {
      const [statusLabel, statusTone] = DELIVERY_STATUS[d.status] || [d.status, "plain"];
      return h("li", { class: "row" },
        h("div", { class: "row-main" },
          h("div", { class: "row-title" }, badge(statusLabel, statusTone), h("span", { text: `发往 ${endpointName(d.target.endpoint)} 的批次` })),
          h("div", { class: "row-sub", text: `${bytes(d.body.size)} · ${number(d.chunk_count)} 个分块 · 已核验 ${bytes(receivedBytes(d.received))}` })),
        h("a", { class: "btn secondary small", href: "#/inbox" }, ACTIONABLE_BATCH.has(d.status) ? "处理" : "查看"));
    })));
  }
  if (pair.state === "active" && !pair.issue && !legacy) card.append(orderCheck(pair));
  if (pair.state === "active" && !legacy) card.append(pairHistoryFold(pair));
  card.append(metaLine([["配对", pair.pair_id], ["版本", pair.revision],
    pair.claude_desktop_id ? ["Claude 桌面任务", pair.claude_desktop_id] : null]));
  return card;
}

/* Open legacy items first; retired ones also appear in the pair list below with their history. */
function legacySection() {
  const data = state.legacy;
  if (!data) return null;
  const section = h("section", { class: "section" },
    sectionHead("旧配对", "升级前留下、缺少桌面身份的配对和提案。它们已不能继续同步；不再需要时请解除，解除后历史保留，可以重新配对。", reverifyButton()));
  const open = openLegacy();
  if (data.error) {
    section.append(callout("warn", "读不到旧配对的详情", `${explain(data.error)} 下面按配对列表列出缺少桌面身份的配对；读到详情之前不能解除。`));
  }
  if (!open.length) return data.error ? section : null;
  section.append(h("ul", { class: "rows" }, open.map((item) => legacyRow(item))));
  if ((data.missing || []).length) {
    section.append(h("p", { class: "hint", text: `有 ${number(data.missing.length)} 条还没读到详情（列表很长或刚有变化），刷新后再处理；在此之前它们仍按旧配对对待。` }));
  }
  return section;
}

function orderCheck(pair) {
  const preview = freshOrderPreview(pair.pair_id);
  const host = h("div", { class: "actions" });
  host.append(button("检查两端新增", {
    size: "small",
    onClick: () => act(host, async () => {
      const result = await api(`/v1/sync/pairs/${enc(pair.pair_id)}/order-preview`, { method: "POST" });
      if (result.left_new.length && result.right_new.length) {
        state.orders.set(pair.pair_id, result);
        toast("两端都有新增内容，请到待处理中选择顺序。", "info");
      } else {
        state.orders.delete(pair.pair_id);
        toast(`两端没有同时出现新增（${endpointName(pair.members.left.identity.endpoint)} ${result.left_new.length} 条，${endpointName(pair.members.right.identity.endpoint)} ${result.right_new.length} 条），不需要选择顺序。`, "ok");
      }
    }),
  }));
  if (preview) host.append(h("a", { class: "btn primary small", href: "#/inbox" }, "选择顺序"));
  return host;
}

function pairHistoryFold(pair) {
  const form = formFor(`history:${pair.pair_id}`, { open: false });
  const body = h("div", { class: "fold-body" });
  const fold = h("details", { class: "fold", open: form.open }, h("summary", { text: "迁移记录" }), body);
  const fill = () => {
    const cached = state.pairHistory.get(pair.pair_id);
    if (!cached) body.replaceChildren(h("p", { class: "muted", text: "正在读取…" }));
    else if (cached.error) body.replaceChildren(h("p", { class: "muted", text: explain(cached.error) }));
    else if (!cached.length) body.replaceChildren(h("p", { class: "muted", text: "没有迁移记录。" }));
    else body.replaceChildren(recoveryHistory(cached).querySelector(".rows"));
  };
  const load = async () => {
    try {
      state.pairHistory.set(pair.pair_id, (await api(`/v1/sync/pairs/${enc(pair.pair_id)}/recoveries`)).recoveries);
    } catch (error) {
      state.pairHistory.set(pair.pair_id, { error });
    }
    if (fold.isConnected) fill();
  };
  fold.addEventListener("toggle", () => {
    if (fold.open === form.open) return;
    form.open = fold.open;
    if (fold.open) {
      fill();
      load();
    }
  });
  if (form.open) {
    fill();
    if (!state.pairHistory.has(pair.pair_id)) load();
  }
  return fold;
}

/* ---------- Sources ---------- */

async function loadSelected(refreshSources = false) {
  try {
    const result = refreshSources
      ? await api("/v1/archive/refresh", { method: "POST" })
      : await api("/v1/archive/selected");
    state.selected = result.selected;
    state.selectedError = null;
  } catch (error) {
    if (error.code === "authentication" || error.code === "network") noteFailure(error);
    state.selected = state.selected || [];
    state.selectedError = error;
  }
  if (ui.route === "sources" || ui.route === "archive") renderView();
}

function viewSources() {
  const page = h("div", { class: "page" },
    pageHead("来源", "已选择归档的会话、同名候选与客户端清单。发现会话和核查清单只读本机元数据，不会自动归档或开启 hook。"));
  const banner = connectionBanner();
  if (banner) page.append(banner);
  page.append(selectedSection(), candidatesSection(), discoverySection(), inventorySection());
  return page;
}

function selectedSection() {
  const section = h("section", { class: "section" },
    sectionHead("已选来源", "服务存续期间会持续采集这些来源。", button("补采", {
      size: "small", iconName: "refresh",
      onClick: async (event) => {
        event.currentTarget.disabled = true;
        await loadSelected(true);
        if (state.selectedError) toast(explain(state.selectedError), "error");
        else toast("已补采已选来源；不会触发同步。", "ok");
      },
    })));
  if (state.selected === null) {
    section.append(h("p", { class: "muted", text: "正在读取…" }));
    return section;
  }
  if (state.selectedError) section.append(callout("warn", "读取未完成", explain(state.selectedError)));
  if (!state.selected.length) {
    section.append(emptyState("还没有选择来源", "可以在下方“发现会话”中查找并归档；配对流程也会自动归档唯一的同名候选。"));
    return section;
  }
  section.append(h("ul", { class: "rows" }, state.selected.map(selectedRow)));
  return section;
}

function selectedRow(item) {
  const source = item.source;
  return h("li", { class: "row" },
    h("div", { class: "row-main" },
      h("div", { class: "row-title" }, endpointChip(source.identity.endpoint), h("strong", { text: source.title || "（未命名）" }),
        item.last_error ? badge("采集出错", "danger") : null),
      h("div", { class: "row-sub" }, "会话 ", idTag(source.identity.session_id), ` · ${source.source_format} · 上次检查 ${ago(item.last_checked)}`),
      item.last_error ? h("div", { class: "row-sub warn-text", text: codeText(item.last_error) }) : null),
    h("div", { class: "row-side" },
      item.latest
        ? h("a", { class: "btn secondary small", href: `#/archive/${enc(item.latest)}` }, icon("archive"), "查看原文")
        : h("span", { class: "hint", text: "尚无快照" })));
}

function candidatesSection() {
  const data = state.candidates;
  const section = h("section", { class: "section" },
    sectionHead("同名候选", "按客户端项目归属匹配的同名会话。读取会重新解析本机客户端元数据。", button(data ? "重新读取" : "读取候选与归属", {
      size: "small", iconName: "refresh",
      onClick: async (event) => {
        event.currentTarget.disabled = true;
        try {
          state.candidates = await api("/v1/sync/candidates");
        } catch (error) {
          state.candidates = { error };
        }
        renderView();
      },
    })));
  if (!data) return section;
  if (data.error) {
    section.append(callout("warn", "读取未完成", explain(data.error)));
    return section;
  }
  const sourceByKey = new Map(data.sources.map((source) => [source.source_key, source]));
  if (data.warnings.length) {
    section.append(callout("warn", "有同名但归属未知的来源", h("ul", null, data.warnings.map((warning) => {
      const source = sourceByKey.get(warning.source_key);
      return h("li", null, source ? [endpointChip(source.identity.endpoint), " ", source.title || "（未命名）"] : warning.source_key.slice(0, 12));
    })), h("p", { text: "这些来源尚不能排除，也不能计入配对。请核对客户端元数据后重新读取。" })));
  }
  if (data.candidates.length) {
    section.append(h("ul", { class: "rows" }, data.candidates.map(candidateRow)));
  } else {
    section.append(h("p", { class: "muted", text: "已选来源中没有可配对的同名候选。已配对或已选择不配对的组合不会再列出。" }));
  }
  if (data.sources.length) {
    const rows = data.sources.map((source) => {
      const project = source.client_project;
      const notes = [...source.blockers, ...source.warnings].map((code) => h("div", { class: "hint", text: codeText(code) }));
      return h("tr", null,
        h("td", { class: "wrap" }, endpointChip(source.identity.endpoint), " ", source.title || "（未命名）"),
        h("td", { class: "wrap" }, membershipText(project),
          project.kind === "unknown" && source.project_issue_message ? h("div", { class: "hint", text: source.project_issue_message }) : null),
        h("td", { class: "wrap" }, h("span", { class: "path", text: displayDirectory(project) || "—" })),
        h("td", { text: number(source.ordinary_parts) }),
        h("td", { class: "wrap" }, notes));
    });
    const head = h("tr", null, ["会话", "项目归属", "目录（原样大小写）", "普通片段", "提示"].map((title) => h("th", { text: title })));
    const table = h("div", { class: "table-wrap" }, h("table", null, h("thead", null, head), h("tbody", null, rows)));
    section.append(h("details", { class: "fold" },
      h("summary", { text: `全部已选来源的归属（${data.sources.length}）` }),
      h("div", { class: "fold-body" }, table)));
  }
  return section;
}

function candidateRow(candidate) {
  const left = candidate.left;
  const right = candidate.right;
  const row = h("li", { class: "row" },
    h("div", { class: "row-main" },
      h("div", { class: "row-title" }, h("strong", { text: left.title || "（未命名）" }), h("span", { class: "chip", text: membershipText(left.client_project) })),
      h("div", { class: "row-sub" }, endpointChip(left.identity.endpoint), " ", idTag(left.identity.session_id), "  ",
        endpointChip(right.identity.endpoint), " ", idTag(right.identity.session_id))));
  row.append(h("div", { class: "row-side" }, button("提出配对请求", {
    size: "small",
    onClick: () => act(row, async () => {
      const pair = await api("/v1/sync/link", {
        method: "POST",
        body: { left_snapshot: left.snapshot, right_snapshot: right.snapshot, left_branch: left.branch, right_branch: right.branch },
      });
      if (pair.state === "proposed") {
        toast("已提出配对请求，请在待处理中确认范围。", "ok");
        location.hash = "#/inbox";
      } else {
        toast(pair.state === "rejected" ? "这一对会话此前已选择不配对。" : "这一对会话已经配对。", "info");
      }
    }),
  })));
  return row;
}

function discoverySection() {
  const form = formFor("discovery", { roots: "" });
  const data = state.discovery;
  const textarea = h("textarea", { id: "discovery-roots", rows: 3, placeholder: "每行一个目录，例如 Codex 或 Claude 的本机会话记录目录" });
  textarea.value = form.roots;
  textarea.addEventListener("input", () => {
    form.roots = textarea.value;
  });
  const section = h("section", { class: "section" },
    sectionHead("发现会话", "只读列出目录中的会话；选择归档后，服务存续期间会持续采集该来源。"),
    h("div", { class: "field" }, h("label", { for: "discovery-roots", text: "来源目录" }), textarea),
    h("div", { class: "actions" }, button("查找会话", {
      size: "small", iconName: "search",
      onClick: async (event) => {
        const roots = form.roots.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
        if (!roots.length) {
          toast("请先填写至少一个目录。", "error");
          return;
        }
        event.currentTarget.disabled = true;
        try {
          const query = roots.map((root) => `roots=${enc(root)}`).join("&");
          state.discovery = await api(`/v1/archive/sessions?${query}`);
        } catch (error) {
          state.discovery = { error };
        }
        renderView();
      },
    })));
  if (!data) return section;
  if (data.error) {
    section.append(callout("warn", "查找未完成", explain(data.error)));
    return section;
  }
  if (data.issues.length) {
    const counts = {};
    for (const issue of data.issues) counts[issue.code] = (counts[issue.code] || 0) + 1;
    section.append(callout("warn", `有 ${data.issues.length} 个文件未能识别`, h("ul", null,
      Object.entries(counts).map(([code, count]) => h("li", { text: `${codeText(code)}（${count}）` })))));
  }
  if (!data.sessions.length) {
    section.append(h("p", { class: "muted", text: "没有找到可识别的会话。" }));
    return section;
  }
  section.append(h("p", { class: "hint", text: "查找结果 5 分钟内可用于归档；过期后请重新查找。" }),
    h("ul", { class: "rows" }, data.sessions.map((session) => {
      const row = h("li", { class: "row" },
        h("div", { class: "row-main" },
          h("div", { class: "row-title" }, endpointChip(session.identity.endpoint), h("strong", { text: session.title || "（未命名）" })),
          h("div", { class: "row-sub" }, "会话 ", idTag(session.identity.session_id), ` · ${session.source_format}`)));
      row.append(h("div", { class: "row-side" }, button("归档此来源", {
        size: "small",
        onClick: () => act(row, async () => {
          await api("/v1/archive/select-key", { method: "POST", body: { source_key: session.source_key } });
          await loadSelected();
        }, { success: "已保存到本机。服务运行期间会持续采集这个来源；原客户端里的对话不受影响。" }),
      })));
      return row;
    })));
  return section;
}

const OUTCOME = {
  unrelated: ["无关，已放行", "ok"],
  unique: ["唯一同名候选", "info"],
  ambiguous: ["同名候选有歧义", "warn"],
  unverified: ["无法核验", "danger"],
  unavailable: ["清单不可用", "danger"],
};

const PROBLEM_CODE = {
  candidate_fields_unknown: "可能同名，但名称、项目或身份读不出",
  duplicate_inventory_identity: "身份重复，无法判断是哪一条",
  multiple_same_title_members: "同名同项目的会话不止一个",
  current_identity_unknown: "当前会话的身份读不出",
  current_project_unknown: "当前会话的项目读不出",
  current_title_unknown: "当前会话的名称读不出",
  current_missing_from_inventory: "清单里找不到当前会话",
  current_inventory_conflict: "清单与当前会话的读取结果不一致",
  codex_inventory_unavailable: "Codex 会话没有读全",
  claude_inventory_unavailable: "Claude 会话没有读全",
  inventory_timeout: "读取超时",
};

const FIELD_LABEL = { identity: "身份", title: "名称", project: "项目" };

function titleLabel(title, titleState) {
  if (titleState === "unnamed") return "（未命名）";
  if (titleState === "unknown" || !title) return "（名称读不出）";
  return `「${title}」`;
}

function projectLabel(kind, name) {
  if (kind === "projectless") return "明确未归入项目";
  if (kind === "project") return name || "未命名项目";
  return "读不出";
}

function problemsTable(items) {
  const head = h("tr", null, ["端", "名称", "项目", "标识", "读不出的字段", "原因"].map((title) => h("th", { text: title })));
  const rows = items.map((item) => h("tr", null,
    h("td", null, endpointChip(item.endpoint)),
    h("td", { class: "wrap", text: titleLabel(item.title, item.title_state) }),
    h("td", { class: "wrap", text: projectLabel(item.project_kind, item.project_name) }),
    h("td", null, idTag((item.identity && item.identity.session_id) || item.actor_id)),
    h("td", { text: (item.fields || []).map((field) => FIELD_LABEL[field] || field).join("、") || "—" }),
    h("td", { class: "wrap", text: PROBLEM_CODE[item.code] || codeText(item.code) })));
  return h("div", { class: "table-wrap" }, h("table", null, h("thead", null, head), h("tbody", null, rows)));
}

function diagnosisView(data) {
  const [label, tone] = OUTCOME[data.outcome] || [data.outcome, "plain"];
  const current = data.current;
  const nodes = [
    h("div", { class: "actions" }, badge(label, tone), h("span", { class: "hint", text: reasonInfo(data.reason)[1] })),
    h("dl", { class: "facts" },
      fact("当前会话", [endpointChip(current.endpoint), " ", titleLabel(current.title, current.title_state)]),
      fact("项目", projectLabel(current.project_kind, current.project_name)),
      fact("相关会话", data.relevant_complete ? "都能核验" : "有读不出的项"),
      fact("整份清单", data.complete ? "完整" : "有读不出的项（不一定影响这个会话）"),
      fact("读取时间", when(data.observed_at)),
      data.pair_id ? fact("配对", idTag(data.pair_id)) : null),
  ];
  if (data.items && data.items.length) nodes.push(problemsTable(data.items));
  if (data.problems_truncated) {
    nodes.push(h("p", { class: "hint", text: `共 ${number(data.problem_count)} 项，只保留并列出前 ${number(data.retained_problem_count)} 项。` }));
  }
  nodes.push(h("p", { class: "hint", text: "诊断只在本次服务运行期间保留最近的有限记录，服务重启后清空；不含工作目录、来源路径、正文或原始错误。" }));
  return nodes;
}

async function showDiagnosis(diagnosisId) {
  const dialog = byId("dialog");
  const body = byId("dialog-body");
  byId("dialog-title").textContent = "清单诊断";
  body.replaceChildren(h("p", { class: "muted", text: "正在读取…" }));
  if (!dialog.open) dialog.showModal();
  try {
    body.replaceChildren(...diagnosisView(await api(`/v1/inventory/diagnostics/${enc(diagnosisId)}?start=0&limit=100`)));
  } catch (error) {
    body.replaceChildren(callout("warn", "读取未完成", error.code === "not_found"
      ? "这份诊断已不在保留范围内：服务只保留最近的有限诊断，重启后清空。重新在原会话提交一次即可生成新的诊断。"
      : explain(error)));
  }
}

function coverageText(item) {
  if (item.complete && !(item.issues || []).length) {
    return item.identities && item.identities.length ? `已读取配置的 ${item.identities.length} 个身份（不代表整个客户端）` : "已读全";
  }
  return `没有读全：${(item.issues || []).map((code) => PROBLEM_CODE[code] || codeText(code)).join("；") || "原因未知"}`;
}

function diagnosesFold() {
  const form = formFor("diagnoses", { open: false });
  const body = h("div", { class: "fold-body" });
  const fold = h("details", { class: "fold", open: form.open }, h("summary", { text: "最近的入口诊断" }), body);
  const fill = () => {
    const cached = state.diagnoses;
    if (!cached) {
      body.replaceChildren(h("p", { class: "muted", text: "正在读取…" }));
      return;
    }
    if (cached.error) {
      body.replaceChildren(h("p", { class: "muted", text: explain(cached.error) }));
      return;
    }
    if (!cached.items.length) {
      body.replaceChildren(h("p", { class: "muted", text: "本次服务运行期间还没有入口诊断。" }));
      return;
    }
    const head = h("tr", null, ["时间", "入口", "当前会话", "判定", "问题项", ""].map((title) => h("th", { text: title })));
    const rows = cached.items.map((item) => {
      const [label, tone] = OUTCOME[item.outcome] || [item.outcome, "plain"];
      return h("tr", null,
        h("td", { text: when(item.observed_at) }),
        h("td", { class: "wrap" }, h("code", { text: item.scope_id })),
        h("td", { class: "wrap" }, endpointChip(item.current.endpoint), " ", titleLabel(item.current.title, item.current.title_state)),
        h("td", null, badge(label, tone)),
        h("td", { text: number(item.problem_count) }),
        h("td", null, button("查看", { size: "small", onClick: () => showDiagnosis(item.diagnosis_id) })));
    });
    setChildren(body, h("div", { class: "table-wrap" }, h("table", null, h("thead", null, head), h("tbody", null, rows))),
      cached.total > cached.items.length ? h("p", { class: "hint", text: `共 ${number(cached.total)} 份，显示最新的 ${cached.items.length} 份。` }) : null);
  };
  const load = async () => {
    try {
      state.diagnoses = await api("/v1/inventory/diagnostics?start=0&limit=20");
    } catch (error) {
      state.diagnoses = { error };
    }
    if (fold.isConnected) fill();
  };
  fold.addEventListener("toggle", () => {
    if (fold.open === form.open) return;
    form.open = fold.open;
    if (fold.open) {
      fill();
      load();
    }
  });
  if (form.open) {
    fill();
    load();
  }
  return fold;
}

function inventorySection() {
  const data = state.inventory;
  const section = h("section", { class: "section" },
    sectionHead("客户端清单", "只读两端本机会话元数据。已证明无关的会话不影响提交；当前或相关会话无法核验、所需范围没有读全，或同名候选有歧义时，才会拦下，具体原因见那次的诊断。", button("核查清单", {
      size: "small", iconName: "refresh",
      onClick: async (event) => {
        event.currentTarget.disabled = true;
        try {
          state.inventory = { ...(await api("/v1/inventory/refresh", { method: "POST" })), checked_at: Date.now() / 1000 };
        } catch (error) {
          state.inventory = { error };
        }
        renderView();
      },
    })));
  if (data && data.error) section.append(callout("warn", "核查未完成", explain(data.error)));
  if (data && !data.error) {
    // Rows with an unverified native mapping arrive separately and carry no invented identity.
    const all = [...(data.members || []), ...(data.unverified_members || [])];
    const endpointOf = (member) => (member.identity ? member.identity.endpoint : member.endpoint_hint || "unknown");
    const unreadable = (member) => !member.identity || member.identity_issue || member.fields_trusted === false
      || member.title_state === "unknown" || member.project.kind === "unknown";
    const perEndpoint = {};
    for (const member of all) perEndpoint[endpointOf(member)] = (perEndpoint[endpointOf(member)] || 0) + 1;
    section.append(data.complete
      ? callout("ok", "清单完整", `本次读取的会话都能核验，约 ${Math.round(data.expires_in_seconds)} 秒内有效；服务心跳不会延长，重启后须重新读取。`)
      : callout("warn", "清单不完整", "这不一定影响提交：只有与某个会话相关的会话无法核验、所需范围没有读全或存在歧义时，那个会话才会被拦下。被拦时可在“待处理”里查看那次的诊断。",
        data.issues && data.issues.length ? h("ul", null, data.issues.map((code) => h("li", { text: PROBLEM_CODE[code] || codeText(code) }))) : null));
    section.append(h("dl", { class: "facts" },
      (data.coverage || []).map((item) => fact(`${endpointName(item.endpoint)} 读取范围`, coverageText(item))),
      Object.entries(perEndpoint).map(([endpoint, count]) => fact(endpointName(endpoint), `${number(count)} 个会话`)),
      fact("名称读不出", `${number(all.filter((m) => m.title_state === "unknown").length)} 个`),
      fact("项目读不出", `${number(all.filter((m) => m.project.kind === "unknown").length)} 个`),
      fact("读取时间", when(data.observed_at || data.checked_at))));
    const problems = all.filter(unreadable);
    if (problems.length) {
      const rows = problems.map((member) => h("li", { class: "row" }, h("div", { class: "row-main" },
        h("div", { class: "row-title" }, endpointChip(endpointOf(member)), h("strong", { text: titleLabel(member.title, member.title_state) })),
        h("div", { class: "row-sub" }, "标识 ", idTag((member.identity && member.identity.session_id) || member.actor_id),
          ` · 项目：${projectLabel(member.project.kind, member.project.name)}`,
          member.identity_issue ? ` · ${codeText(member.identity_issue)}` : "",
          member.project.issue ? ` · ${codeText(member.project.issue)}` : ""))));
      section.append(h("details", { class: "fold" },
        h("summary", { text: `读不出的会话（${problems.length}）` }),
        h("div", { class: "fold-body" },
          h("p", { class: "hint", text: "只有与某个会话可能同名的条目才会影响那个会话的提交；其余仅供核对。" }),
          h("ul", { class: "rows" }, rows))));
    }
  }
  section.append(diagnosesFold());
  return section;
}

/* ---------- Archive ---------- */

function freshArchive(snapshot) {
  return {
    snapshot,
    overview: null,
    error: null,
    tab: "records",
    records: [],
    cursor: null,
    total: null,
    done: false,
    loading: false,
    search: { query: "", hits: [], cursor: null, ran: false, loading: false, scanned: 0, totalRecords: 0, complete: true },
    pages: {},
    verify: null,
  };
}

async function openSnapshot(snapshot) {
  if (state.archive && state.archive.snapshot === snapshot && (state.archive.overview || state.archive.error)) return;
  state.archive = freshArchive(snapshot);
  renderView();
  try {
    state.archive.overview = await api(`/v1/archive/snapshots/${enc(snapshot)}`);
  } catch (error) {
    state.archive.error = error;
  }
  if (ui.route === "archive") renderView();
  if (!state.archive.error) await loadRecords();
}

async function loadRecords() {
  const archive = state.archive;
  if (!archive || archive.loading || archive.done) return;
  archive.loading = true;
  if (ui.route === "archive") renderView();
  try {
    const body = { snapshot_id: archive.snapshot, branch: "all", limit: 20 };
    if (archive.cursor) Object.assign(body, { next_index: archive.cursor.next_index, byte_offset: archive.cursor.byte_offset });
    const page = await api("/v1/archive/browse", { method: "POST", body });
    archive.records.push(...page.records);
    archive.cursor = page.next_cursor;
    archive.total = page.total;
    archive.done = !page.next_cursor;
  } catch (error) {
    reportError(error);
  }
  archive.loading = false;
  if (ui.route === "archive") renderView();
}

function viewArchive() {
  if (!ui.param) return archiveIndex();
  const archive = state.archive && state.archive.snapshot === ui.param ? state.archive : null;
  const overview = archive && archive.overview;
  const source = overview && overview.source;
  const page = h("div", { class: "page" },
    pageHead(source ? source.title || "（未命名）" : "原文", "固定快照中的原始记录。按页读取，一页不代表完整历史。",
      h("a", { class: "btn secondary", href: "#/archive" }, "返回列表")));
  const banner = connectionBanner();
  if (banner) page.append(banner);
  if (!archive || (!overview && !archive.error)) {
    page.append(h("p", { class: "muted", text: "正在读取快照…" }));
    return page;
  }
  if (archive.error) {
    page.append(callout("warn", "快照不可读", explain(archive.error)));
    return page;
  }
  page.append(h("section", { class: "card" }, h("dl", { class: "facts" },
    fact("会话", [endpointChip(source.identity.endpoint), " ", idTag(source.identity.session_id)]),
    fact("快照", idTag(overview.snapshot_id)),
    fact("采集时间", when(overview.captured_at)),
    fact("记录", `${number(overview.record_count)} 条 · 外置依赖 ${number(overview.dependency_count)} 个`),
    fact("缺口", overview.gap_total ? gapSummaryText(overview.gap_summary) : "无"))));
  const tabs = [["records", "记录"], ["search", "检索"], ["gaps", "缺口"], ["branches", "分支"], ["dependencies", "外置依赖"], ["verify", "校验"]];
  page.append(h("div", { class: "tabs", role: "tablist" }, tabs.map(([id, label]) => h("button", {
    type: "button", role: "tab", "aria-selected": archive.tab === id ? "true" : "false",
    onclick: () => {
      archive.tab = id;
      renderView();
      if (["gaps", "branches", "dependencies"].includes(id) && !archive.pages[id]) loadMetadata(id, 0);
    },
  }, label))));
  const body = {
    records: archiveRecords,
    search: archiveSearch,
    gaps: () => metadataTable("gaps"),
    branches: () => metadataTable("branches"),
    dependencies: () => metadataTable("dependencies"),
    verify: archiveVerify,
  }[archive.tab]();
  page.append(body);
  return page;
}

function archiveIndex() {
  const page = h("div", { class: "page" }, pageHead("原文", "选择一个本机已保存来源的最新快照，查看原始记录、检索原文或核对缺口。"));
  const banner = connectionBanner();
  if (banner) page.append(banner);
  if (state.selected === null) {
    page.append(h("p", { class: "muted", text: "正在读取…" }));
    return page;
  }
  if (state.selectedError) page.append(callout("warn", "读取未完成", explain(state.selectedError)));
  const ready = state.selected.filter((item) => item.latest);
  if (!ready.length) {
    page.append(emptyState("还没有可查看的快照", "在“来源”页选择归档后，这里会列出它们的最新快照。"));
    return page;
  }
  page.append(h("ul", { class: "rows" }, ready.map(selectedRow)));
  return page;
}

function resolvePointer(document, pointer) {
  if (pointer === "") return document;
  if (typeof pointer !== "string" || !pointer.startsWith("/")) return undefined;
  let current = document;
  for (const raw of pointer.slice(1).split("/")) {
    const key = raw.replace(/~1/g, "/").replace(/~0/g, "~");
    if (current === null || typeof current !== "object" || !Object.prototype.hasOwnProperty.call(current, key)) return undefined;
    current = current[key];
  }
  return current;
}

function textBlock(value, code) {
  const text = typeof value === "string" ? value : JSON.stringify(value, null, 2);
  const pre = h("pre", { class: `text-block${code || typeof value !== "string" ? " code" : ""}` });
  if (text.length <= TEXT_LIMIT) {
    pre.textContent = text;
    return pre;
  }
  pre.textContent = text.slice(0, TEXT_LIMIT);
  const more = button(`显示全部（共 ${number(text.length)} 字）`, { tone: "ghost", size: "small" });
  more.addEventListener("click", () => {
    pre.textContent = text;
    more.remove();
  });
  return h("div", null, pre, more);
}

function partView(part, value) {
  const label = KIND_LABEL[part.kind] || part.kind;
  let shown = value;
  // Tool arguments are often a JSON string; indent it for reading. The raw record stays below.
  if (part.kind === "tool_call" && typeof value === "string" && /^\s*[[{]/.test(value)) {
    try {
      shown = JSON.parse(value);
    } catch (_) {
      shown = value;
    }
  }
  const content = value === undefined
    ? h("p", { class: "hint", text: "未能按指针取出内容，请查看原始记录。" })
    : textBlock(shown, part.kind === "tool_call" || part.kind === "tool_result");
  if (FOLDED_KINDS.has(part.kind)) {
    return h("details", { class: "part" }, h("summary", { class: "part-label", text: `${label}（已折叠）` }), content);
  }
  return h("div", { class: "part" },
    h("div", { class: "part-label", text: part.call_id ? `${label} · 调用 ${shortId(part.call_id, 14)}` : label }), content);
}

function recordView(record) {
  let parsed;
  if (record.utf8 !== null && record.complete && record.offset === 0) {
    try {
      parsed = JSON.parse(record.utf8);
    } catch (_) {
      parsed = undefined;
    }
  }
  const kinds = [...new Set((record.parts || []).map((part) => part.kind))];
  const node = h("article", { class: "record" },
    h("header", { class: "record-head" },
      h("span", { class: "ordinal", text: `#${record.ordinal}` }),
      kinds.map((kind) => h("span", { class: `chip kind-${kind}`, text: KIND_LABEL[kind] || kind })),
      record.timestamp ? h("time", { text: isoTime(record.timestamp) }) : null,
      record.sidechain ? badge("旁支", "plain") : null,
      record.issues && record.issues.length ? badge(`问题 ${record.issues.length}`, "warn") : null,
      !record.complete ? badge("本页只含部分字节", "warn") : null));
  const pointer = { snapshot_id: state.archive.snapshot, ordinal: record.ordinal, sha256: record.sha256 };
  if (parsed !== undefined && record.parts && record.parts.length) {
    for (const part of record.parts) node.append(partView(part, resolvePointer(parsed, part.pointer)));
  } else if (!record.complete || record.offset) {
    node.append(h("div", { class: "part" },
      h("p", { class: "hint", text: record.offset
        ? `这一页续接同一条记录（自偏移 ${number(record.offset)} 字节）。`
        : "这一页只含这条记录的开头部分，无法按指针解析。" }),
      h("div", { class: "actions" }, button("查看整条记录", { size: "small", onClick: () => showRecord(pointer, "完整记录") }))));
  } else if (!record.parts || !record.parts.length) {
    node.append(h("p", { class: "part hint", text: "没有可识别的普通内容（可能是元数据或尚未支持的结构）。原始记录保留在下方。" }));
  } else {
    node.append(h("p", { class: "part hint", text: "这条记录无法按 JSON 解析，请查看原始记录。" }));
  }
  if (record.issues && record.issues.length) {
    node.append(h("p", { class: "part hint", text: `解析提示：${record.issues.join("，")}` }));
  }
  node.append(h("details", { class: "raw" },
    h("summary", { text: `原始记录（${bytes(record.byte_length)}${record.offset ? `，自偏移 ${number(record.offset)}` : ""}）` }),
    h("pre", { text: record.utf8 !== null ? record.utf8 : "这一页结束在多字节字符中间，无法按 UTF-8 显示；原始字节以 Base64 保留。" }),
    h("div", { class: "actions" }, h("span", { class: "hint", text: record.pointer }), copyButton(record.pointer, "复制原文指针"))));
  return node;
}

function archiveRecords() {
  const archive = state.archive;
  const wrap = h("div", { class: "stack" });
  if (!archive.records.length && archive.loading) {
    wrap.append(h("p", { class: "muted", text: "正在读取记录…" }));
    return wrap;
  }
  wrap.append(h("p", { class: "hint", text: `已显示 ${number(archive.records.length)} 个条目，快照共 ${number(archive.total)} 条记录。大记录可能拆成多页返回。` }));
  wrap.append(...archive.records.map(recordView));
  if (!archive.done) {
    wrap.append(h("div", { class: "load-more" }, button(archive.loading ? "正在读取…" : "加载下一页", {
      disabled: archive.loading, onClick: () => loadRecords(),
    })));
  } else if (archive.records.length) {
    wrap.append(h("p", { class: "hint", text: "已到达快照末尾。" }));
  }
  return wrap;
}

function highlighted(hit) {
  // The service counts Unicode code points; JavaScript strings index UTF-16 units.
  const chars = Array.from(hit.excerpt);
  const start = Math.min(chars.length, Math.max(0, hit.character_start - hit.excerpt_start));
  const end = Math.min(chars.length, Math.max(start, hit.character_end - hit.excerpt_start));
  return h("p", null, chars.slice(0, start).join(""),
    h("mark", { text: chars.slice(start, end).join("") }), chars.slice(end).join(""));
}

async function runSearch(more) {
  const archive = state.archive;
  const search = archive.search;
  if (!search.query.trim()) {
    toast("请输入要检索的原文字串。", "error");
    return;
  }
  search.loading = true;
  renderView();
  try {
    const body = { snapshot_id: archive.snapshot, query: search.query, branch: "all", limit: 20 };
    if (more && search.cursor) body.cursor = search.cursor;
    const page = await api("/v1/search", { method: "POST", body });
    search.hits = more ? [...search.hits, ...page.hits] : page.hits;
    search.cursor = page.next_cursor;
    search.scanned = (more ? search.scanned : 0) + page.scanned_records;
    search.totalRecords = page.total_records;
    search.complete = page.complete;
    search.ran = true;
  } catch (error) {
    reportError(error);
  }
  search.loading = false;
  renderView();
}

function archiveSearch() {
  const search = state.archive.search;
  const input = h("input", { type: "search", maxlength: 512, placeholder: "区分大小写的原文字串", "aria-label": "检索原文" });
  input.value = search.query;
  input.addEventListener("input", () => {
    search.query = input.value;
  });
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter") runSearch(false);
  });
  const wrap = h("div", { class: "stack" },
    h("div", { class: "inline-form" }, input, button(search.loading ? "检索中…" : "检索", {
      tone: "primary", iconName: "search", disabled: search.loading, onClick: () => runSearch(false),
    })),
    h("p", { class: "hint", text: "匹配普通用户、助手和工具记录中解码后的字符串，不含思考或配置内容。游标锁定这个快照和查询，源文件之后增长不影响结果。" }));
  if (!search.ran) return wrap;
  wrap.append(h("p", { class: "hint", text: `已扫描 ${number(search.scanned)} / ${number(search.totalRecords)} 条记录，命中 ${number(search.hits.length)} 处。` }));
  for (const hit of search.hits) {
    wrap.append(h("div", { class: "hit" },
      h("div", { class: "hit-head" }, h("span", { class: "ordinal", text: `#${hit.evidence.ordinal}` }), h("code", { text: hit.field }),
        button("查看记录", { size: "small", onClick: () => showRecord(hit.evidence, "检索命中") })),
      highlighted(hit)));
  }
  if (search.cursor) {
    wrap.append(callout("info", search.hits.length ? "还有未扫描的部分" : "目前没有命中，但还没扫描完",
      "本页扫描预算用完，不能据此认定全文没有结果。请继续检索。",
      h("div", { class: "actions" }, button("继续检索", { size: "small", disabled: search.loading, onClick: () => runSearch(true) }))));
  } else if (!search.hits.length) {
    wrap.append(emptyState("全文没有命中", "已经扫描完这个快照的全部普通记录。"));
  }
  return wrap;
}

async function loadMetadata(kind, start) {
  const archive = state.archive;
  try {
    const page = await api(`/v1/archive/snapshots/${enc(archive.snapshot)}/${kind}?start=${start}&limit=50`);
    const previous = archive.pages[kind];
    archive.pages[kind] = start && previous ? { ...page, items: [...previous.items, ...page.items] } : page;
  } catch (error) {
    archive.pages[kind] = { error };
  }
  if (ui.route === "archive" && archive.tab === kind) renderView();
}

function metadataTable(kind) {
  const page = state.archive.pages[kind];
  if (!page) return h("p", { class: "muted", text: "正在读取…" });
  if (page.error) return callout("warn", "读取未完成", explain(page.error));
  if (!page.items.length) {
    return emptyState({ gaps: "没有缺口", branches: "没有分支", dependencies: "没有外置依赖" }[kind], null);
  }
  const columns = {
    gaps: [["类型", (gap) => gapLabel(gap.code)], ["记录", (gap) => (gap.record ? `#${gap.record}` : "—")],
      ["字节范围", (gap) => (gap.start !== null && gap.start !== undefined ? `${number(gap.start)}–${number(gap.end)}` : "—")],
      ["阻断", (gap) => (gap.blocking ? "是" : "否")]],
    branches: [["分支", (branch) => branch.branch_id], ["记录数", (branch) => number(branch.record_count)], ["状态", (branch) => branch.status]],
    dependencies: [["序号", (dep) => `#${dep.index}`], ["所在记录", (dep) => `#${dep.source.record}`],
      ["状态", (dep) => dep.status], ["大小", (dep) => bytes(dep.size)], ["SHA-256", (dep) => (dep.sha256 ? shortId(dep.sha256, 16) : "—")]],
  }[kind];
  const wrap = h("div", { class: "stack" },
    h("div", { class: "table-wrap" }, h("table", null,
      h("thead", null, h("tr", null, columns.map(([title]) => h("th", { text: title })))),
      h("tbody", null, page.items.map((item) => h("tr", null, columns.map(([, value]) => h("td", { class: "wrap", text: value(item) }))))))),
    h("p", { class: "hint", text: `显示 ${number(page.items.length)} / ${number(page.total)} 项。${kind === "dependencies" ? "依赖的本机路径不在列表中显示。" : ""}` }));
  if (page.next_start !== null && page.next_start !== undefined) {
    wrap.append(h("div", { class: "load-more" }, button("加载更多", { size: "small", onClick: () => loadMetadata(kind, page.next_start) })));
  }
  return wrap;
}

function archiveVerify() {
  const archive = state.archive;
  const run = async (checkSource) => {
    archive.verify = { loading: true };
    renderView();
    try {
      archive.verify = { result: await api(`/v1/archive/snapshots/${enc(archive.snapshot)}/verify?check_source=${checkSource}`), checkSource };
    } catch (error) {
      archive.verify = { error };
    }
    renderView();
  };
  const wrap = h("div", { class: "stack" },
    h("p", { class: "hint", text: "校验只说明归档完整性，与对方是否收到、模型是否理解无关；不推进同步位置。" }),
    h("div", { class: "actions" },
      button("校验归档", { tone: "primary", onClick: () => run(false) }),
      button("同时核对源文件", { onClick: () => run(true) })));
  const verify = archive.verify;
  if (!verify) return wrap;
  if (verify.loading) wrap.append(h("p", { class: "muted", text: "正在校验…" }));
  else if (verify.error) wrap.append(callout("danger", "校验未通过或无法完成", explain(verify.error)));
  else {
    const show = (key, value) => {
      if (typeof value === "boolean") return value ? "是" : "否";
      if (key === "gap_summary" && Array.isArray(value)) return value.length ? gapSummaryText(value) : "无";
      return typeof value === "object" && value !== null ? JSON.stringify(value) : String(value);
    };
    wrap.append(h("p", { class: "hint", text: verify.checkSource ? "已同时核对源文件。" : "未核对源文件。" }),
      h("div", { class: "table-wrap" }, h("table", null, h("tbody", null,
        Object.entries(verify.result).map(([key, value]) => h("tr", null,
          h("th", { text: VERIFY_LABEL[key] || key }),
          h("td", { class: "wrap", text: show(key, value) })))))));
  }
  return wrap;
}

async function showRecord(pointer, label) {
  const dialog = byId("dialog");
  const body = byId("dialog-body");
  byId("dialog-title").textContent = `${label} · 记录 #${pointer.ordinal}`;
  body.replaceChildren(h("p", { class: "muted", text: "正在读取…" }));
  if (!dialog.open) dialog.showModal();
  // Decode the authoritative Base64 bytes as one stream; invalid UTF-8 is reported, never replaced.
  const decoder = new TextDecoder("utf-8", { fatal: true });
  let text = "";
  let invalid = false;
  const pre = h("pre");
  const status = h("p", { class: "hint" });
  const read = async (offset) => {
    const page = await api(`/v1/archive/snapshots/${enc(pointer.snapshot_id)}/records/${pointer.ordinal}?sha256=${enc(pointer.sha256)}&offset=${offset}`);
    const raw = Uint8Array.from(atob(page.data_base64), (c) => c.charCodeAt(0));
    const more = page.next_offset !== null && page.next_offset !== undefined;
    if (!invalid) {
      try {
        text += decoder.decode(raw, { stream: more });
      } catch (_) {
        invalid = true;
      }
    }
    pre.textContent = invalid ? "这条记录含有非 UTF-8 字节，不能按文本显示；原始字节以 Base64 保留，可用 CLI 的 read 命令取得。" : text;
    status.replaceChildren("快照 ", idTag(pointer.snapshot_id),
      ` · 已读取 ${bytes(more ? page.next_offset : page.total_bytes)} / ${bytes(page.total_bytes)}`);
    return page;
  };
  try {
    const first = await read(0);
    const actions = h("div", { class: "actions" });
    // Offer an indented view once the whole record is here; the default stays byte-exact text.
    const offerFormat = () => {
      if (invalid) return;
      let parsed;
      try {
        parsed = JSON.parse(text);
      } catch (_) {
        return;
      }
      let formatted = false;
      const toggle = button("格式化显示", { size: "small" });
      toggle.addEventListener("click", () => {
        formatted = !formatted;
        pre.textContent = formatted ? JSON.stringify(parsed, null, 2) : text;
        toggle.textContent = formatted ? "显示原样" : "格式化显示";
      });
      actions.append(toggle);
    };
    let next = first.next_offset;
    if (next !== null && next !== undefined) {
      const more = button("继续读取", { size: "small" });
      more.addEventListener("click", async () => {
        more.disabled = true;
        try {
          next = (await read(next)).next_offset;
        } catch (error) {
          reportError(error);
        }
        if (next === null || next === undefined) {
          more.remove();
          offerFormat();
        } else {
          more.disabled = false;
        }
      });
      actions.append(more);
    } else {
      offerFormat();
    }
    body.replaceChildren(status, pre, actions);
  } catch (error) {
    body.replaceChildren(callout("warn", "读取未完成", explain(error)));
  }
}

/* ---------- Service ---------- */

function viewService() {
  const status = state.status;
  const page = h("div", { class: "page" },
    pageHead("服务", "本机服务、实际数据目录、功能开关和各入口的最近判定。", refreshButton()));
  const banner = connectionBanner();
  if (banner) page.append(banner);
  if (!status) return page;
  const store = status.store_directory;
  page.append(h("section", { class: "section" }, sectionHead("本机服务"),
    h("div", { class: "card" }, h("dl", { class: "facts" },
      fact("连接", ui.connection === "online" ? "已连接（只监听本机）" : "未连接"),
      fact("数据目录", store ? h("span", { class: "id" }, h("span", { class: "path", text: store }), copyButton(store, "复制数据目录")) : "未提供"),
      fact("存储 ID", idTag(status.store_id)),
      fact("状态版本", String(status.generation))))));
  const capabilities = status.capabilities || {};
  const capabilityRows = [
    ["explicit_sync", "显式同步", "配对、批次、回执核对与恢复用例。"],
    ["native_hooks", "原生入口", "服务配置了原生入口；不代表客户端已加载插件或完成验收。"],
    ["native_identity", "原生身份采集", "用 hook 观察当前会话身份，有效期 5 分钟。"],
    ["search_pack", "检索与上下文包", "固定快照的原文检索与目录。"],
  ];
  page.append(h("section", { class: "section" }, sectionHead("功能"),
    h("ul", { class: "rows" }, capabilityRows.map(([key, title, detail]) => h("li", { class: "row" },
      h("div", { class: "row-main" }, h("div", { class: "row-title" }, h("strong", { text: title })), h("div", { class: "row-sub", text: detail })),
      capabilities[key] ? badge("已启用", "ok") : badge("未启用", "plain"))))));
  page.append(nativeSection(), offlineSection(store), diagnosticsHistory());
  return page;
}

function nativeSection() {
  const rows = nativeResults();
  const section = h("section", { class: "section" },
    sectionHead("入口最近判定", "只记录本次服务运行期间各入口的最后一次判定，不代表正文回执。"));
  if (!rows.length) {
    section.append(h("p", { class: "muted", text: "本次运行中还没有入口触发。" }));
    return section;
  }
  section.append(h("div", { class: "table-wrap" }, h("table", null,
    h("thead", null, h("tr", null, ["入口", "判定", "原因", "关联"].map((title) => h("th", { text: title })))),
    h("tbody", null, rows.map(([scope, result]) => {
      const [title, detail] = reasonInfo(result.reason);
      return h("tr", null,
        h("td", { class: "wrap" }, h("code", { text: scope })),
        h("td", null, result.allowed ? badge("放行", "ok") : badge("拦截", "warn")),
        h("td", { class: "wrap" }, h("strong", { text: title }), h("div", { class: "hint", text: detail })),
        h("td", { class: "wrap" },
          result.pair_id ? h("div", null, "配对 ", idTag(result.pair_id)) : null,
          result.delivery_id ? h("div", null, "批次 ", idTag(result.delivery_id)) : null,
          result.open_panel ? h("div", { class: "hint", text: "已请求打开面板" }) : null,
          result.inventory_check_id
            ? button("查看诊断", { size: "small", onClick: () => showDiagnosis(result.inventory_check_id) }) : null,
          result.legacy_check_id
            ? button(`查看旧配对（${number(result.legacy_total)}）`, { size: "small", onClick: () => showLegacyCheck(result.legacy_check_id) }) : null));
    })))));
  return section;
}

function commandLine(text) {
  return h("div", { class: "command-line" }, h("pre", { class: "command", text }), copyButton(text, "复制命令"));
}

function offlineSection(store) {
  const quoted = store ? `"${store}"` : "<数据目录>";
  const scopes = nativeResults().map(([scope]) => scope);
  const scope = scopes.length === 1 ? scopes[0] : "<入口 ID>";
  return h("section", { class: "section" },
    sectionHead("离线解除与草稿", "服务不在线或需要暂时停用本工具时使用。只影响本工具，不表示已同步，也不改变接收水位。"),
    h("div", { class: "card" },
      h("p", { text: "停用一条原生入口（服务离线时也有效）；处理完毕后恢复：" }),
      commandLine(`agent-context-hub --store ${quoted} pause --scope ${scope}`),
      commandLine(`agent-context-hub --store ${quoted} resume --scope ${scope}`),
      h("p", { text: "取回被拦下的原话（不会自动重发）。草稿保留 30 天，到期后清理；列表会显示到期时间，取回不会删除草稿：" }),
      commandLine(`agent-context-hub --store ${quoted} drafts`),
      commandLine(`agent-context-hub --store ${quoted} draft <草稿 ID>`),
      scopes.length > 1 ? h("p", { class: "hint", text: `本次运行中出现过的入口：${scopes.join("、")}` }) : null,
      h("p", { class: "hint", text: "源码运行时把 agent-context-hub 换成 python -X utf8 scripts/run_hub.py。显式指定 --store 时，这些命令不解析客户端配置；恢复暂停不会修复配置，也不会提交原话。" })));
}

function diagnosticsHistory() {
  const decided = (state.requests || []).filter((request) => request.state !== "pending");
  const section = h("section", { class: "section" }, sectionHead("诊断请求记录", "doctor --request-confirmation 生成的合成请求。"));
  if (!decided.length) {
    section.append(h("p", { class: "muted", text: "尚无已记录的选择。" }));
    return section;
  }
  section.append(h("ul", { class: "rows" }, decided.map((request) => h("li", { class: "row" },
    h("div", { class: "row-main" }, h("div", { class: "row-title" }, h("strong", { text: request.title })),
      h("div", { class: "row-sub", text: `${when(request.decided_at)} · 版本 ${request.revision}` })),
    request.choice === "confirm" ? badge("已确认", "ok") : badge("不采用", "plain")))));
  return section;
}

/* ---------- Startup ---------- */

/* ---------- Messaging (mode B) ---------- */

/*
 * Installing B for a project is the consent: its conversations message each other directly,
 * with no join, binding or confirmation step here. The panel shows the directory, the queues
 * and whole-round replies, and offers only the service's three decisions: cancel an unsent
 * task, abandon an issued one, continue a paused chain. A verified route, a configured
 * qualification or a running status is never evidence that a message was delivered.
 */
const TASK_PAGE_LIMIT = 50;
const TASK_PAGE_CAP = 20;
const DONE_SHOWN = 50;

const PERMISSION_MODE = {
  default: "默认（逐项确认）",
  acceptEdits: "自动接受编辑",
  plan: "计划模式",
  auto: "自动审核",
  dontAsk: "不询问",
  bypassPermissions: "跳过确认",
};

// "Unknown" proves nothing: not paused, not unsupported.
const RUNTIME_STATUS = {
  running_idle: ["运行中 · 空闲", "ok"],
  running_busy: ["运行中 · 正忙", "info"],
  not_running: ["没有运行", "plain"],
  paused: ["已暂停", "plain"],
  unknown: ["状态未知", "plain"],
};

const TASK_STATE = {
  queued: ["已受理，等待送达", "info"],
  budget_paused: ["额度用完，已暂停", "warn"],
  waking: ["正在唤醒对方", "info"],
  delivering: ["正在发送", "info"],
  delivered: ["已发送", "info"],
  awaiting_reply: ["等待回复", "info"],
  // The receiver's whole round ended; that is not proof the task itself succeeded.
  reply_received: ["已拿到回复", "info"],
  blocked: ["暂未发出", "warn"],
  not_sent: ["没有发出", "plain"],
  unknown: ["结果不明", "danger"],
  cancelled: ["已取消", "plain"],
  abandoned: ["已放弃", "plain"],
};
const TASK_ENDED = new Set(["reply_received", "not_sent", "cancelled", "abandoned"]);
const TASK_UNSENT = new Set(["queued", "budget_paused", "waking", "blocked"]);
const TASK_SENT = new Set(["delivering", "delivered", "awaiting_reply"]);

const TASK_REASON = {
  fifo_wait: "前面还有发给这个对话的任务，按顺序等待",
  ordering_barrier: "前面有一条结果不明的任务，后面的先不发",
  receiver_busy_queued: "对方正在处理消息，等它处理完再发",
  waking: "正在自动唤醒对方，窗口可能会切过去",
  wake_failed: "自动唤醒没有成功，请手动打开这个对话",
  wake_unavailable: "这个对话不能自动唤醒，请手动打开它",
  runtime_status_unknown: "读不到对方现在是否在运行，先不发",
  native_route_unverified: "这个对话的原生通道还没核验，先不发",
  delivery_mode_unavailable: "对方不支持这种发送方式",
  chain_budget_exhausted: "这条任务链本期 12 次额度已用完；在链上任一对话里亲自发一条消息就会恢复",
  human_origin_unverified: "读不出这条消息是不是你亲自发的，这条链先不给额度",
  human_message_id_unverified: "这条人工消息缺少可用的消息 ID",
  origin_chain_ambiguous: "来源不能唯一归到一条任务链，不会发出",
  runtime_generation_changed: "对话已换代（例如清空过），任务停止",
  outside_installed_project: "旧版服务限制了项目范围，请核对服务版本",
  messaging_not_enabled: "B 尚未启用",
  session_identity_unverified: "核对不了对话的身份，先不发",
  target_not_found: "找不到目标对话",
  receiver_writing: "对方正在接收另一条消息，稍后再发",
  permit_unavailable: "发送许可暂时不能发出",
  source_unverified: "读不了对方的日志文件，先不发",
  source_unstable: "对方的日志正在变化，稍后再发",
  source_generation_changed: "对方的日志换代或被改写，结果不明",
  native_input_pending: "已写出，还没在对方记录里看到这条消息",
  native_end_pending: "对方已收到，正在处理",
  native_mode_changed: "实际的发送方式与请求的不同",
  native_attempt_unknown: "已尝试发送，结果不明；不会重发",
  receiver_result_missing: "接收端没有报告发送结果，结果不明；不会重发",
  restart_after_permit: "发出许可后服务重启，结果不明；不会重发",
  worker_failed: "发送过程出错，结果不明；不会重发",
  worker_timeout_or_invalid_result: "发送过程超时或出错，结果不明；不会重发",
  native_io_failed: "发送时读写出错，结果不明；不会重发",
  native_result_unrecognized: "认不出发送结果，按不明处理；不会重发",
  receiver_state_changed: "发送前对方状态变了，这次没有写出",
  permit_expired: "发送许可过期，这次没有写出",
  native_rejected: "对方客户端拒收了这条消息",
  receiver_identity_unverified: "接收端身份核对没通过，这次没有写出",
  native_pipe_owner_changed: "对方的接收通道已变化，这次没有写出",
  service_instance_changed: "服务已重启，这次没有写出",
  worker_start_failed: "发送程序没能启动，这次没有写出",
  message_too_large: "消息超过单次上限",
  native_body_mismatch: "对方记录里的正文与发出的不一致，结果按不明处理",
  native_input_ambiguous: "对方记录里有不止一处匹配，结果按不明处理",
  native_input_conflict: "对方记录里有互相矛盾的匹配，结果按不明处理",
  native_final_conflict: "对方这次处理的最终回复有冲突，结果按不明处理",
  hook_interrupted: "对方这次处理被钩子中断，结果不明",
  native_compaction_unknown: "对方处理中途压缩了上下文，结果不明",
  observation_limit: "对方日志太大，超出观察范围，结果不明",
  native_evidence_unavailable: "读不到对方的日志证据，结果不明",
  user_cancelled: "你取消了这条任务",
  user_abandoned: "你放弃了这条任务；Hub 不再等它的回复",
  sender_abandoned: "发送方已放弃；不撤回、不退回次数，Hub 不再等它的回复",
  sender_abandon_requires_unknown: "发送方只能放弃自己结果不明的任务",
};

const NOTICE_STATE = {
  not_needed: ["不需要通知", "plain"],
  pending: ["等待通知发送方", "info"],
  blocked: ["通知暂未发出", "warn"],
  issued: ["通知已写出，未确认", "info"],
  delivered: ["已通知发送方", "info"],
  not_sent: ["通知没有发出", "plain"],
  unknown: ["通知结果不明", "danger"],
  suppressed: ["发送方已自己读取，不再通知", "plain"],
};

// Codes the service may add later still show, as their raw code.
const UPGRADE_REASON = {
  version_changed: "有一端的程序升级了",
  code_changed: "B 用到的代码改过了，要复查后重启",
  compatibility_unavailable: "读不到兼容记录",
  compatibility_disabled: "兼容记录还没启用",
  profile_changed: "资格文件变了",
};

const INSTALL_STATE = {
  unmanaged: ["没有用 b 命令安装", "plain"],
  partial: ["只装了一部分", "warn"],
  installed: ["已安装", "ok"],
  disabled: ["已停用", "plain"],
};

const SCAN_STATE = {
  unconfigured: ["未启用", "plain"],
  ready: ["正常", "ok"],
  catching_up: ["正在补读", "info"],
  blocked: ["读取受阻", "warn"],
};

const INSTALL_PART = { service: "后台服务", codex: "Codex 配置", claude: "Claude 配置" };

const CHAIN_STATE = {
  budget_paused: ["额度用完，已暂停", "warn"],
  waiting: ["进行中", "info"],
  complete: ["已结束", "plain"],
};

const reasonText = (code) => String(code || "").startsWith("receiver_not_ready:")
  ? `接收端尚未就绪（最近声明身份的报到被拒，仅供排查）：${codeText(String(code).slice(19))}`
  : TASK_REASON[code] || codeText(code);

function messagingFilters() {
  return formFor("messaging-sessions", { endpoint: "", runtime_status: "", project_key: "", query: "" });
}

/* Pages of one snapshot only: if the list changes between pages, start over once. */
async function loadSessionPages(filters, pages) {
  for (let attempt = 0; ; attempt += 1) {
    const items = [];
    let cursor = null;
    let read = 0;
    try {
      do {
        const params = new URLSearchParams({ limit: "20" });
        for (const [key, value] of Object.entries(filters)) if (value.trim()) params.set(key, value.trim());
        if (cursor) params.set("cursor", cursor);
        const data = await api(`/v2/messaging/sessions?${params}`);
        items.push(...data.sessions);
        cursor = data.next_cursor;
        read += 1;
      } while (cursor && read < pages);
      return { items, cursor };
    } catch (error) {
      if (error.code !== "cursor_snapshot_changed" || attempt) throw error;
    }
  }
}

/* Tasks arrive oldest first in pages, so the whole list (up to a cap) is read before grouping. */
async function loadTaskPages() {
  for (let attempt = 0; ; attempt += 1) {
    const items = [];
    let cursor = null;
    let read = 0;
    try {
      do {
        const data = await api(`/v2/messaging/tasks?limit=${TASK_PAGE_LIMIT}${cursor ? `&cursor=${enc(cursor)}` : ""}`);
        for (const queue of data.receiver_queues) items.push(...queue.tasks);
        cursor = data.next_cursor;
        read += 1;
      } while (cursor && read < TASK_PAGE_CAP);
      items.sort((a, b) => a.enqueue_sequence - b.enqueue_sequence);
      return { items, truncated: !!cursor };
    } catch (error) {
      // Any task changing state invalidates later pages; restart rather than mix snapshots.
      if (error.code !== "cursor_snapshot_changed" || attempt >= 2) throw error;
    }
  }
}

function messagingFingerprint(model) {
  // Activity times move whenever a listed chat writes its log; alone they need no re-render.
  return JSON.stringify(model, (key, value) => (key === "last_activity" ? undefined : value));
}

async function loadMessaging({ quiet = false } = {}) {
  const seq = ++ui.messagingSeq;
  // Each list fails on its own; an unreadable list is shown as unreadable, never as empty.
  const part = (promise) => promise.catch((error) => {
    if (error.code === "authentication" || error.code === "network") throw error;
    return { error };
  });
  let next;
  try {
    const [status, sessions, tasks, chains] = await Promise.all([
      api("/v2/messaging/status"),
      part(loadSessionPages({ ...messagingFilters() }, ui.messagingSessionPages)),
      part(loadTaskPages()),
      part(api("/v2/messaging/chains").then((data) => ({ items: data.chains }))),
    ]);
    next = { status, sessions, tasks, chains };
  } catch (error) {
    // A slower, older read must not overwrite what a newer read or a decision already showed.
    if (seq !== ui.messagingSeq) return;
    if (error.code === "authentication" || error.code === "network") {
      state.messaging = { error };
      ui.messagingFingerprint = null;
      noteFailure(error);
      return;
    }
    next = { error };
  }
  if (seq !== ui.messagingSeq) return;
  for (const session of (next.sessions && next.sessions.items) || []) {
    ui.messagingProjects.set(session.project.key,
      session.project.kind === "projectless" ? "无项目" : session.project.directory || "项目未知");
  }
  const fingerprint = messagingFingerprint(next);
  const changed = fingerprint !== ui.messagingFingerprint;
  ui.messagingFingerprint = fingerprint;
  state.messaging = next;
  if (ui.route !== "messaging" || (quiet && !changed) || ui.busy) return;
  if (editing()) ui.deferredRender = true;
  else renderView();
}

/* Run one panel decision, then show the service's current facts; never retry a decision. */
async function messagingAct(scope, task, success) {
  ui.messagingSeq += 1; // reads started before this decision are now stale
  const ok = await act(scope, task, { success });
  await loadMessaging();
  return ok;
}

/* The reply text is immutable; pages are appended until the cursor runs out. */
async function loadReply(groupId, more = false) {
  const entry = ui.messagingReplies.get(groupId) || { text: "", cursor: null, sha256: null };
  if (entry.loading) return;
  entry.loading = true;
  ui.messagingReplies.set(groupId, entry);
  renderView();
  try {
    const params = new URLSearchParams({ limit: "16384" });
    if (more && entry.cursor) params.set("cursor", entry.cursor);
    const page = await api(`/v2/messaging/replies/${enc(groupId)}?${params}`);
    if (more && page.reply_sha256 !== entry.sha256) throw new ApiError("reply_cursor_invalid");
    Object.assign(entry, {
      text: (more ? entry.text : "") + page.text,
      cursor: page.next_cursor,
      sha256: page.reply_sha256,
      end: page.returned_byte_range[1],
      total: page.total_bytes,
      error: null,
    });
  } catch (error) {
    if (error.code === "authentication" || error.code === "network") noteFailure(error);
    entry.error = error;
    if (error.code === "reply_cursor_invalid") Object.assign(entry, { text: "", cursor: null, sha256: null });
  }
  entry.loading = false;
  renderView();
}

/* A <details> that stays open across re-renders. */
function fold(key, summary, ...body) {
  const node = h("details", { class: "fold", open: ui.messagingOpen.has(key) },
    h("summary", { text: summary }), h("div", { class: "fold-body" }, body));
  node.addEventListener("toggle", () => {
    if (node.open) ui.messagingOpen.add(key);
    else ui.messagingOpen.delete(key);
  });
  return node;
}

function sessionName(session) {
  return session && session.title ? `「${session.title}」` : "（未命名）";
}

/*
 * "claude:local_…" and "codex:<uuid>". Codex thread IDs are time-ordered, so chats started
 * within the same minute share a prefix: show the tail too.
 */
function sessionTag(id) {
  if (!id) return h("span", { class: "muted", text: "—" });
  const rest = String(id).slice(String(id).indexOf(":") + 1);
  const head = rest.startsWith("local_") ? 14 : 8;
  const text = rest.length > head + 6 ? `${rest.slice(0, head)}…${rest.slice(-4)}` : rest;
  return h("span", { class: "id" }, h("code", { title: id, text }), copyButton(id, "复制完整 ID"));
}

function permissionText(observation) {
  if (!observation || !observation.mode) return "未知";
  const name = PERMISSION_MODE[observation.mode] || observation.mode;
  return observation.observed_at ? `${name} · 记录于 ${ago(observation.observed_at)}` : name;
}

function modeChip(task) {
  const name = (mode) => (mode === "insert" ? "插入" : "排队");
  const changed = task.effective_mode && task.effective_mode !== task.delivery_mode;
  return h("span", { class: "chip", text: changed ? `${name(task.delivery_mode)}，实际${name(task.effective_mode)}` : name(task.delivery_mode) });
}

/* Directory rows carry the current facts; task snapshots fill in sessions not listed. */
function messagingView(model) {
  const peers = new Map();
  const tasks = model.tasks.items || [];
  for (const task of tasks) {
    peers.set(task.sender.session_id, task.sender);
    peers.set(task.receiver.session_id, task.receiver);
  }
  for (const session of model.sessions.items || []) peers.set(session.session_id, session);
  return { ...model, peers, taskList: tasks, taskById: new Map(tasks.map((task) => [task.request_id, task])) };
}

/*
 * Messaging itself happens inside the Codex and Claude conversations. This page is for
 * troubleshooting: problems first, then the details needed to understand them.
 */
function viewMessaging() {
  const page = h("div", { class: "page" },
    pageHead("传话", "对话之间直接在 Codex 和 Claude 里互发任务，平时不用打开这一页。这里用来排查：哪条没发出、结果不明、唤醒失败、额度用完或升级后暂停；取消、放弃和重置额度也在这里。",
      refreshButton(() => loadMessaging())));
  const banner = connectionBanner();
  if (banner) page.append(banner);
  if (ui.connection !== "online") {
    page.append(emptyState("暂时读不到传话状态", explain(ui.lastError)));
    return page;
  }
  const model = state.messaging;
  if (!model) {
    page.append(h("p", { class: "loading", text: "正在读取…" }));
    return page;
  }
  if (model.error) {
    page.append(emptyState("暂时读不到传话状态", explain(model.error)));
    return page;
  }
  const enabled = model.status.messaging_enabled ?? !!model.status.installed_projects.length;
  if (!enabled) {
    page.append(emptyState("B 尚未启用", "通过 b 命令完成安装后，本机不同项目和无项目对话都可以互发。"));
    return page;
  }
  const view = messagingView(model);
  page.append(issueSection(view), chainSection(view), queueSection(view));
  const replies = replySection(view);
  if (replies) page.append(replies);
  page.append(sessionSection(view), statusSection(view));
  return page;
}

/* ----- Problems ----- */

// Waiting for these is normal operation, not something to troubleshoot.
const NORMAL_WAIT = new Set([
  "fifo_wait", "receiver_busy_queued", "waking", "ordering_barrier", "chain_budget_exhausted",
  "receiver_writing", "permit_unavailable", "source_unstable",
]);
const RECENT_SECONDS = 86400;

function copyTextButton(text, label) {
  return button(label, {
    size: "small", iconName: "copy",
    onClick: async () => {
      try {
        await navigator.clipboard.writeText(text);
        toast("已复制。", "ok", 2500);
      } catch (_) {
        toast("复制失败，请手动选择文本。", "error");
      }
    },
  });
}

/*
 * Automatic compatibility is reported per endpoint. Only actionable failures appear
 * here; waiting for a process/signature is quiet. The panel never grants qualification.
 */
function upgradeBlock(upgrade) {
  if (!upgrade) return null;
  const failures = Object.entries(upgrade.endpoints || {}).filter(([, value]) =>
    [value.identity, value.receive, value.wake].includes("maintenance"));
  if (!upgrade.sending_paused) {
    if (!failures.length) return null;
    const block = callout("danger", "部分客户端能力需要适配",
      h("ul", { class: "lines" }, failures.map(([name, value]) => h("li", null,
        `${name === "claude" ? "Claude" : "Codex"}：`,
        value.identity === "maintenance" ? "此端收发暂停" : "发往此端的消息或唤醒暂停",
        " · ", codeText(value.reason || "native_route_unverified")))),
      h("p", { text: "另一端可用的能力照常工作。原回执和已有回复保留，已经发出的消息不会重发。" }),
      upgrade.summary ? copyTextButton(upgrade.summary, "复制摘要") : null);
    block.id = "upgrade-pause";
    return block;
  }
  if (upgrade.state !== "paused") {
    return callout("info", "正式资格还没配置，B 不会发出任务",
      "按启用步骤核对两端版本、写入资格之后才会开始投递。读取原文和已有回复不受影响。");
  }
  const reason = UPGRADE_REASON[upgrade.reason] || codeText(upgrade.reason || "unknown");
  const rows = (list) => h("ul", { class: "lines" }, (list || []).map((item) => h("li", null,
    h("strong", { text: item.component }), " ", item.version || "（无版本号）", " · ",
    h("span", { class: "path", text: item.path }))));
  const block = callout("danger", `B 已暂停发出新任务：${reason}`,
    h("p", { text: `检测于 ${upgrade.observed_at ? ago(upgrade.observed_at) : "—"}。排队的任务、原回执和回复都还在，可以照常查看；已经发出的不会重发。把下面这段摘要复制给 Codex，由它适配；兼容的客户端版本变化会由服务自动核对并恢复，无需人工批准。` }),
    upgrade.summary ? h("pre", { class: "text-block", text: upgrade.summary }) : null,
    h("div", { class: "actions" },
      upgrade.summary ? copyTextButton(upgrade.summary, "复制摘要") : null,
      upgrade.recheck_command ? h("span", { class: "hint" }, "核对命令：", h("code", { text: upgrade.recheck_command })) : null),
    (upgrade.baseline || []).length || (upgrade.current || []).length
      ? fold(`upgrade-${upgrade.event_id || "current"}`, "已核对的版本和现在的版本",
        h("p", { class: "hint", text: "已核对的：" }), rows(upgrade.baseline),
        h("p", { class: "hint", text: "现在的：" }), rows(upgrade.current))
      : null);
  block.id = "upgrade-pause";
  return block;
}

function issueSection(view) {
  const section = h("section", { class: "section" },
    sectionHead("需要留意的问题", "只列升级后暂停、没发出、结果不明、唤醒失败、额度用完和通知没送到这类情况；正常排队和等回复不算。"));
  const upgrade = upgradeBlock(view.status.upgrade);
  if (upgrade) section.append(upgrade);
  const issues = messagingIssues(view);
  if (!issues.length) {
    const open = view.taskList.filter((task) => !TASK_ENDED.has(task.state));
    section.append(callout(upgrade ? "info" : "ok", upgrade ? "没有发现其他问题" : "没有发现问题", view.tasks.error ? "" : open.length
      ? `现在有 ${open.length} 条任务未结束，其中 ${open.filter((task) => TASK_SENT.has(task.state)).length} 条已发出、在等回复。`
      : "现在没有未结束的任务。"));
    return section;
  }
  section.append(h("ul", { class: "rows" }, issues.map((issue) => h("li", { class: "row" },
    h("div", { class: "row-main" },
      h("div", { class: "row-title" }, badge(issue.label, issue.tone), h("strong", { text: issue.title })),
      issue.text ? h("div", { class: "row-sub", text: issue.text }) : null),
    issue.target ? h("div", { class: "actions" }, jumpLink(issue.target, "查看")) : null))));
  return section;
}

function messagingIssues(view) {
  const issues = [];
  const name = (session) => sessionName(view.peers.get(session.session_id) || session);
  const configured = view.status.qualification_configured || {};
  if (!configured.codex && !configured.claude) {
    issues.push({ label: "未打开", tone: "warn", title: "两个端的原生通道都没打开", text: "通道默认关闭，核对版本后才会打开。在此之前任务只会排队，不会真的发给任何对话。" });
  }
  for (const warning of view.status.warnings || []) issues.push({ label: "出错", tone: "danger", title: "后台处理出错", text: codeText(warning) });
  for (const [label, part] of [["会话目录", view.sessions], ["任务", view.tasks], ["任务链", view.chains]]) {
    if (part.error) issues.push({ label: "读不到", tone: "warn", title: `读不到${label}`, text: explain(part.error) });
  }
  const installation = view.status.installation;
  if (installation && installation.state === "partial") {
    const missing = Object.entries(installation.parts || {}).filter(([, done]) => !done).map(([part]) => INSTALL_PART[part] || part);
    issues.push({ label: "没装全", tone: "warn", title: "B 只装了一部分",
      text: `还缺：${missing.join("、") || "（未列出）"}。装全之前，缺的那一端收不到也发不出任务。` });
  }
  const scan = view.status.human_message_scan;
  if (scan && (scan.state === "blocked" || (scan.issues || []).length)) {
    const where = (scan.issues || []).map((item) => {
      const session = view.peers.get(item.session_id);
      return `${session ? sessionName(session) : item.session_id}：${reasonText(item.code)}`;
    });
    issues.push({ label: "读取受阻", tone: "warn", title: "有对话里的人工消息没读成",
      text: `${where.join("；") || "原因未列出"}。受影响的任务链先保留未发的任务；不用为此再发一遍相同的消息。` });
  }
  for (const chain of view.chains.items || []) {
    if (chain.state !== "budget_paused") continue;
    const root = view.peers.get(chain.root_session);
    const epoch = chain.budget_mode === "reset_to_12";
    issues.push({ label: "额度用完", tone: "warn", target: `chain-${chain.chain_id}`,
      title: `${root ? sessionName(root) : "一个对话"}发起的任务链${epoch ? "本期 12 次额度" : ` ${chain.limit} 次额度`}用完了，${chain.paused_intents} 条任务暂停`,
      text: epoch
        ? "在这条链经过的任何一个对话里亲自发一条消息，就会重新算成 12 次；也可以在任务链里点「重置为 12 次」。不需要的话，可以在队列里取消暂停的任务。"
        : "要继续就在任务链里续行 12 次；不需要的话，可以在队列里取消暂停的任务。" });
  }
  // Tasks that will not go out on their own, grouped by receiver and reason.
  const stuck = new Map();
  const now = Date.now() / 1000;
  for (const task of view.taskList) {
    if (task.state === "unknown") {
      const held = view.taskList.filter((other) => other.ordering_barrier === task.request_id && !TASK_ENDED.has(other.state)).length;
      issues.push({ label: "结果不明", tone: "danger", target: `task-${task.request_id}`,
        title: `${name(task.sender)}发给${name(task.receiver)}的一条任务结果不明`,
        text: `${reasonText(task.reason)}${held ? `；后面 ${held} 条因此先不发` : ""}。` });
    } else if (task.state === "blocked" && !NORMAL_WAIT.has(task.reason)) {
      const key = `${task.receiver.session_id}\n${task.reason}`;
      if (!stuck.has(key)) stuck.set(key, { task, count: 0 });
      stuck.get(key).count += 1;
    } else if (task.state === "not_sent" && task.created_at > now - RECENT_SECONDS) {
      issues.push({ label: "没有发出", tone: "warn", target: `task-${task.request_id}`,
        title: `${name(task.sender)}发给${name(task.receiver)}的一条任务没有发出`,
        text: `${reasonText(task.reason)}。需要的话，发送方可以换一个新的任务键再发。` });
    }
    if (task.reply_group_id && (task.reply_notice_state === "unknown" || task.reply_notice_state === "not_sent")) {
      issues.push({ label: "通知没送到", tone: "warn", target: `reply-${task.reply_group_id}`,
        title: `给${name(task.sender)}的结果通知${task.reply_notice_state === "unknown" ? "结果不明" : "没有发出"}`,
        text: "原回执和回复都还在，发送方可以自己读取结果；通知不会自动重发。" });
    }
  }
  for (const { task, count } of stuck.values()) {
    issues.push({ label: "暂未发出", tone: "warn", target: `task-${task.request_id}`,
      title: `发给${name(task.receiver)}的 ${count} 条任务暂未发出`, text: `${reasonText(task.reason)}。` });
  }
  // Several tasks share one notice; report it once.
  const seen = new Set();
  return issues.filter((issue) => {
    const key = `${issue.title}\n${issue.target || ""}`;
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

/* ----- Service status ----- */

/* Fields an older service does not send are shown as missing, never guessed as ready. */
function stateFact(map, value) {
  if (!value) return h("span", { class: "muted", text: "服务没有提供" });
  const [label, tone] = map[value] || [value, "plain"];
  return badge(label, tone);
}

function statusSection(view) {
  const status = view.status;
  const configured = status.qualification_configured || {};
  const installation = status.installation;
  const scan = status.human_message_scan;
  const upgrade = status.upgrade;
  const parts = installation ? Object.entries(installation.parts || {})
    .map(([part, done]) => `${INSTALL_PART[part] || part}${done ? "已装" : "未装"}`).join(" · ") : null;
  return h("section", { class: "section" },
    sectionHead("服务状态", null),
    h("article", { class: "card" },
      h("dl", { class: "facts compact" },
        fact("会话范围", status.routing_scope === "all_local"
          ? "本机 Codex 与 Claude 对话，包括不同项目和无项目对话"
          : h("div", { class: "lines" }, status.installed_projects.map((dir) => h("span", { class: "path", text: dir })))),
        fact("安装", [stateFact(INSTALL_STATE, installation && installation.state), parts ? h("span", { class: "hint", text: ` ${parts}` }) : null]),
        fact("后台服务", status.service
          ? h("span", null, badge("运行中", "ok"), " ", idTag(status.service.instance_id))
          : h("span", { class: "muted", text: "服务没有提供" })),
        fact("原生通道配置", ["codex", "claude"].map((endpoint, index) => [index ? " · " : "",
          `${endpointName(endpoint)}：${configured[endpoint] ? "已配置" : "未配置"}`])),
        fact("版本核对", upgrade
          ? (upgrade.state === "ready" ? badge("已核对", "ok")
            : upgrade.state === "paused" ? badge("升级后暂停", "danger") : badge("资格未配置", "plain"))
          : h("span", { class: "muted", text: "服务没有提供" })),
        fact("额度规则", status.budget_policy
          ? `每期 ${status.budget_policy.batch} 次；链上任何对话里你亲自发消息就重置`
          : h("span", { class: "muted", text: "服务没有提供" })),
        fact("人工消息读取", [stateFact(SCAN_STATE, scan && scan.state),
          scan && scan.last_scan_at ? h("span", { class: "hint", text: ` 上次 ${ago(scan.last_scan_at)}` }) : null]),
        fact("待发的结果通知", `${number(status.pending_notifications)} 条`)),
      h("ul", { class: "hint-list" },
        h("li", { text: "“已配置”只说明配置文件里打开了这个端的通道，不代表对方在线，也不代表已经实测。能不能发给某个对话，看会话目录的“通道”一栏。" }),
        h("li", { text: "“已安装”只说明配置已经写好，不代表每个对话都已加载；对话要在重开后才会加载。" }),
        h("li", { text: "给没在运行的对话发任务时，Hub 会自动打开那个对话，可能把你正在用的窗口切过去。" }),
        h("li", { text: "回复到了以后，Hub 会通知原发送方一次，这可能让它自动多处理一次。" }))));
}

/* ----- Task chains ----- */

function chainSection(view) {
  const section = h("section", { class: "section" },
    sectionHead("任务链", "每条由人发起的任务链每期最多派发 12 次新任务，两端、所有目标共用；转派继承原来的链。用完后新任务暂停并保留；你在链上任何一个对话里亲自发一条消息，就重新算成 12 次，也可以在这里手动重置。"));
  if (view.chains.error) {
    section.append(callout("warn", "暂时读不到任务链", explain(view.chains.error)));
    return section;
  }
  const open = view.chains.items.filter((chain) => chain.state !== "complete");
  const done = view.chains.items.filter((chain) => chain.state === "complete");
  if (open.length) section.append(h("ul", { class: "rows" }, open.map((chain) => chainRow(view, chain))));
  else section.append(h("p", { class: "hint", text: "没有进行中的任务链。" }));
  if (done.length) {
    section.append(fold("chains-done", `已结束的任务链（${done.length}）`, h("ul", { class: "rows" }, done.map((chain) => chainRow(view, chain)))));
  }
  return section;
}

/* `limit` is a lifetime ceiling under reset_to_12; the period balance is `remaining` of 12. */
function chainBudgetText(chain) {
  if (chain.budget_mode !== "reset_to_12") return `链额度 ${chain.used} / ${chain.limit}`;
  return `本期余额 ${chain.remaining} / 12`;
}

function resetText(reset) {
  if (!reset) return "还没有重置过";
  const how = reset.kind === "human" ? "你亲自发的消息" : reset.kind === "panel" ? "在这里手动重置" : reset.kind;
  return `最近一次重置：${how} · ${ago(reset.at)} · 第 ${reset.epoch} 期`;
}

function chainRow(view, chain) {
  const [label, tone] = CHAIN_STATE[chain.state] || [chain.state, "plain"];
  const root = view.peers.get(chain.root_session);
  const epoch = chain.budget_mode === "reset_to_12";
  const resetBy = epoch && chain.last_reset && chain.last_reset.source_session_id
    ? view.peers.get(chain.last_reset.source_session_id) : null;
  const row = h("li", { class: "row", id: `chain-${chain.chain_id}` },
    h("div", { class: "row-main" },
      h("div", { class: "row-title" }, badge(label, tone),
        root ? endpointChip(root.endpoint) : null,
        h("strong", { text: root ? `${sessionName(root)}发起` : "发起的对话不在当前列表" })),
      epoch
        ? h("div", { class: "row-sub" },
          `本期余额 ${chain.remaining} / 12（已预留 ${chain.reserved}，还能新排 ${chain.available_to_reserve}） · 本期已发 ${chain.used_in_epoch} 次 · 历史共发 ${chain.used_total} 次 · 暂停 ${chain.paused_intents} 条 · 未结束 ${chain.pending} 条 · 链 `,
          idTag(chain.chain_id))
        : h("div", { class: "row-sub" },
          `已用 ${chain.used} / 上限 ${chain.limit} · 已预留 ${chain.reserved} · 暂停 ${chain.paused_intents} 条 · 未结束 ${chain.pending} 条 · 链 `,
          idTag(chain.chain_id)),
      epoch ? h("div", { class: "row-sub" }, resetText(chain.last_reset),
        resetBy ? ` · 在${sessionName(resetBy)}` : "") : null));
  const host = h("div", { class: "actions" });
  if (epoch && chain.state !== "complete" && chain.remaining < 12) {
    host.append(button("重置为 12 次", {
      tone: chain.state === "budget_paused" ? "primary" : "ghost", size: "small",
      onClick: () => confirmInline(host,
        "把这条链此后的额度重新算成 12 次，不累加。暂停的任务按原来的顺序继续；结果不明或已经发出的任务不会重发。你在链上任何一个对话里亲自发一条消息，也会自动重置。",
        "确认重置",
        () => messagingAct(row, () => api(`/v2/messaging/chains/${enc(chain.chain_id)}/continue`, {
          method: "POST", body: { revision: chain.revision },
        }), "已重置为 12 次。")),
    }));
  } else if (!epoch && chain.state === "budget_paused") {
    // An older service still adds a batch of 12 on top of the ceiling.
    host.append(button("续行 12 次", {
      tone: "primary", size: "small",
      onClick: () => confirmInline(host,
        `再允许这条链派发 12 次新任务（上限从 ${chain.limit} 变为 ${chain.limit + 12}）。已用的次数不清零；暂停的任务按原来的顺序继续发出。`,
        "确认续行",
        () => messagingAct(row, () => api(`/v2/messaging/chains/${enc(chain.chain_id)}/continue`, {
          method: "POST", body: { revision: chain.revision },
        }), "已续行 12 次。")),
    }));
  }
  if (host.childNodes.length) row.append(host);
  return row;
}

/* ----- Queues ----- */

function queueSection(view) {
  const section = h("section", { class: "section" },
    sectionHead("队列", "按接收方分组。默认插入；需要等对方处理完时显式选择排队。插入：对方正忙时并进它正在处理的消息，和那条消息共用一份回复；对方空闲时就直接发送。结果不明的任务会挡住后面发给同一对话的任务，不会重发。"));
  if (view.tasks.error) {
    section.append(callout("warn", "暂时读不到任务", explain(view.tasks.error)));
    return section;
  }
  if (view.tasks.truncated) {
    section.append(callout("warn", "任务没有读全", `这次只读了最早的 ${TASK_PAGE_LIMIT * TASK_PAGE_CAP} 条任务，之后的没有显示。`));
  }
  const groups = new Map();
  for (const task of view.taskList) {
    const id = task.receiver.session_id;
    if (!groups.has(id)) groups.set(id, { id, open: [], done: [] });
    groups.get(id)[TASK_ENDED.has(task.state) ? "done" : "open"].push(task);
  }
  if (!groups.size) {
    section.append(emptyState("还没有任务", "对话之间发过任务后，会按接收方显示在这里。"));
    return section;
  }
  // Receivers with unfinished work first, by their oldest open task; then the most recent.
  const rank = (group) => (group.open.length ? [0, group.open[0].enqueue_sequence]
    : [1, -group.done[group.done.length - 1].enqueue_sequence]);
  const ordered = [...groups.values()].sort((a, b) => rank(a)[0] - rank(b)[0] || rank(a)[1] - rank(b)[1]);
  section.append(h("div", { class: "stack" }, ordered.map((group) => queueCard(view, group))));
  section.append(h("p", { class: "hint", text: "取消只用于还没发出的任务，预留的次数会退回。放弃用于已发出、还没拿到回复的任务：只解除 Hub 的阻塞，不撤回可能已经送出的消息，也不退回已用的次数；原回执保留，但不再等它的回复。" }));
  return section;
}

function queueCard(view, group) {
  const receiver = view.peers.get(group.id) || group.open.concat(group.done)[0].receiver;
  const [label, tone] = RUNTIME_STATUS[receiver.runtime_status] || RUNTIME_STATUS.unknown;
  const card = h("article", { class: "card", id: `queue-${group.id}` },
    cardHead(`接收方 · ${endpointName(receiver.endpoint)}`, receiver.title || "（未命名）", badge(label, tone),
      group.open.length ? `${group.open.length} 条未结束` : "没有未结束的任务"));
  card.append(h("div", { class: "hint" }, "ID ", sessionTag(group.id)));
  // One note per barrier instead of repeating it on every task it holds back.
  for (const barrier of new Set(group.open.map((task) => task.ordering_barrier).filter(Boolean))) {
    const held = group.open.filter((task) => task.ordering_barrier === barrier).length;
    card.append(callout("warn", `一条结果不明的任务挡住了后面 ${held} 条`,
      h("p", null, "请求 ", jumpLink(`task-${barrier}`, shortId(barrier)),
        " 可能已经送出，也可能没有，Hub 不会重发。为免顺序错乱，后面发给这个对话的任务先不发。要让它们继续，可以放弃那一条：不会撤回消息，也不退回次数。")));
  }
  if (group.open.length) card.append(h("ul", { class: "rows" }, group.open.map((task) => taskRow(view, task))));
  if (group.done.length) {
    const recent = group.done.slice().reverse();
    card.append(fold(`done-${group.id}`, `已结束的任务（${recent.length}）`,
      h("ul", { class: "rows" }, recent.slice(0, DONE_SHOWN).map((task) => taskRow(view, task))),
      recent.length > DONE_SHOWN ? h("p", { class: "hint", text: `只显示最近 ${DONE_SHOWN} 条。` }) : null));
  }
  return card;
}

function taskRow(view, task) {
  const [label, tone] = task.reason === "sender_abandoned" && task.state === "abandoned"
    ? ["发送方已放弃", "plain"] : TASK_STATE[task.state] || [task.state, "plain"];
  const sender = view.peers.get(task.sender.session_id) || task.sender;
  const sub = [
    task.ordering_barrier && !TASK_ENDED.has(task.state)
      ? `等待前一条结果：${task.ordering_barrier}（结果不明；${reasonText(task.ordering_barrier_reason || "unknown")}）`
      : task.reason ? reasonText(task.reason) : null,
    task.queue_position ? `排第 ${task.queue_position} 位` : null,
    task.budget ? chainBudgetText(task.budget) : null,
    task.submitted_at ? `发出于 ${ago(task.submitted_at)}` : `创建于 ${ago(task.created_at)}`,
  ].filter(Boolean).join(" · ");
  const main = h("div", { class: "row-main" },
    h("div", { class: "row-title" }, badge(label, tone), modeChip(task),
      h("span", { class: "muted small", text: "来自" }), endpointChip(sender.endpoint), h("strong", { text: sessionName(sender) }),
      h("code", { class: "field-name", title: "发送方给这项任务定的键", text: task.request_key })),
    h("div", { class: "row-sub" }, sub, " · 请求 ", idTag(task.request_id)));
  const row = h("li", { class: "row", id: `task-${task.request_id}` }, main);
  if (task.parent_request_ids && task.parent_request_ids.length) {
    main.append(h("div", { class: "row-sub" }, "转派自 ", task.parent_request_ids.map((id, index) => [index ? "、" : "", jumpLink(`task-${id}`, shortId(id))])));
  }
  if ((task.origin_candidates && task.origin_candidates.length) || task.reason === "origin_chain_ambiguous") {
    main.append(ambiguityNote(view, task));
  }
  if (task.reply_group_id) {
    const [notice, noticeTone] = NOTICE_STATE[task.reply_notice_state] || [task.reply_notice_state, "plain"];
    main.append(h("div", { class: "row-sub" }, jumpLink(`reply-${task.reply_group_id}`, task.reply_state === "available_shared" ? "查看共用回复" : "查看回复"),
      " · 结果通知：", badge(notice, noticeTone)));
  }
  if (task.state === "not_sent") {
    main.append(h("div", { class: "row-sub", text: "这条确实没有写出。需要再次提交时可用新键；Hub 不会自动重试，原记录保留。" }));
  }
  if (task.state === "cancelled" && task.reason === "user_cancelled") {
    main.append(h("div", { class: "row-sub", text: "已在许可前取消。用户明确重新提出请求时，发送方可用新键建立新任务；原键保持取消，不会自动补发。" }));
  }
  const actions = taskActions(task, row);
  if (actions) row.append(actions);
  return row;
}

function jumpLink(id, label) {
  return h("button", { class: "link", type: "button", onclick: () => locate(id) }, label);
}

/* Source ambiguity is shown as is; there is no way here to pick a chain or start a new one. */
function ambiguityNote(view, task) {
  const candidates = task.origin_candidates || [];
  return callout("warn", "来源不能唯一归到一条任务链",
    "发送方这次处理里并进了来自不同任务链的消息，Hub 无法判断这条新任务该记在哪条链上，所以不会发出。不需要它时可以取消。",
    candidates.length ? h("ul", { class: "lines" }, candidates.map((item) => h("li", null,
      endpointChip(item.sender.endpoint), " ", sessionName(item.sender), " · 请求 ", idTag(item.request_id),
      item.chain_id ? [" · 链 ", idTag(item.chain_id)] : null))) : null);
}

function taskActions(task, row) {
  if (TASK_ENDED.has(task.state)) return null;
  const host = h("div", { class: "actions" });
  if (task.reply_state === "none") {
    host.append(button("取消", {
      tone: "ghost", size: "small",
      onClick: () => confirmInline(host, "取消后这条任务不再发出；它预留的一次额度退回这条链。", "确认取消",
        () => messagingAct(row, () => api(`/v2/messaging/tasks/${enc(task.request_id)}/cancel`, {
          method: "POST", body: { revision: task.revision },
        }), "已取消。")),
    }));
  } else if (task.reply_state === "pending") {
    host.append(button("放弃", {
      tone: "ghost", size: "small",
      onClick: () => confirmInline(host,
        "放弃后，Hub 不再等这条任务的回复，后面发给这个对话的任务可以继续。可能已经送出的消息不会撤回，已用的次数也不退回。",
        "确认放弃",
        () => messagingAct(row, () => api(`/v2/messaging/tasks/${enc(task.request_id)}/abandon`, {
          method: "POST", body: { revision: task.revision },
        }), "已放弃。")),
    }));
  }
  return host.childNodes.length ? host : null;
}

/* ----- Replies ----- */

function replySection(view) {
  if (view.tasks.error) return null; // the queue section already says the tasks are unreadable
  const section = h("section", { class: "section" },
    sectionHead("回复", "每份回复是对方处理完一次消息后的最终回复；处理过程中插进来的任务和原来那条共用这一份。拿到回复只说明对方这次处理结束了，不代表每项任务都完成。"));
  const groups = new Map();
  for (const task of view.taskList) {
    if (!task.reply_group_id) continue;
    if (!groups.has(task.reply_group_id)) groups.set(task.reply_group_id, { id: task.reply_group_id, first: task, last: 0 });
    const group = groups.get(task.reply_group_id);
    group.last = Math.max(group.last, task.enqueue_sequence);
  }
  if (!groups.size) {
    section.append(h("p", { class: "hint", text: "还没有拿到回复。" }));
    return section;
  }
  const ordered = [...groups.values()].sort((a, b) => b.last - a.last);
  section.append(h("div", { class: "stack" }, ordered.map((group) => replyCard(view, group))));
  section.append(h("p", { class: "hint", text: "回复到了以后，Hub 会给每个原发送方发一次结果通知，这会让它自动多处理一次；通知不需要回复。通知没成功也不影响主动读取结果。在面板查看回复不会取消通知。" }));
  return section;
}

/* One card per reply group: the members share one text, never one green check each. */
function replyCard(view, group) {
  const first = group.first;
  const receiver = view.peers.get(first.receiver.session_id) || first.receiver;
  const shared = first.reply_state === "available_shared";
  const ids = first.shared_with && first.shared_with.length ? first.shared_with : [first.request_id];
  const others = first.other_native_input_count || 0;
  const card = h("article", { class: "card", id: `reply-${group.id}` },
    cardHead(`回复 · ${endpointName(receiver.endpoint)}`, receiver.title || "（未命名）",
      badge(shared ? "共用回复" : "单条任务", shared ? "warn" : "plain"),
      first.native_turn_id ? `对方处理记录 ${shortId(first.native_turn_id)}` : null));
  if (shared) {
    card.append(callout("warn", "这是共用的回复，不保证每条都被回答",
      `对方在同一次处理里收到了 ${ids.length} 条经 Hub 发来的任务${others ? `，另有 ${others} 条别的输入（例如用户自己发的消息）` : ""}。它们共用下面这一份最终回复；Hub 不判断每条任务是否都得到了回答。`));
  }
  card.append(h("ul", { class: "rows" }, ids.map((id) => replyMember(view, view.taskById.get(id) || null, id))));
  card.append(replyBody(group.id));
  return card;
}

function replyMember(view, task, id) {
  if (!task) {
    return h("li", { class: "row" }, h("div", { class: "row-main" },
      h("div", { class: "row-sub" }, "请求 ", idTag(id), " 不在这次读到的任务里")));
  }
  const sender = view.peers.get(task.sender.session_id) || task.sender;
  const [notice, tone] = NOTICE_STATE[task.reply_notice_state] || [task.reply_notice_state, "plain"];
  return h("li", { class: "row" },
    h("div", { class: "row-main" },
      h("div", { class: "row-title" }, modeChip(task), h("span", { class: "muted small", text: "来自" }),
        endpointChip(sender.endpoint), h("strong", { text: sessionName(sender) }),
        h("code", { class: "field-name", text: task.request_key })),
      h("div", { class: "row-sub" }, "请求 ", idTag(task.request_id), " · 结果通知：", badge(notice, tone),
        task.notification_id ? [" · 通知 ", idTag(task.notification_id)] : null)));
}

function replyBody(groupId) {
  const entry = ui.messagingReplies.get(groupId);
  const box = h("div", { class: "reply-body" });
  if (!entry || (!entry.text && !entry.loading && !entry.error)) {
    box.append(h("div", { class: "actions" }, button("读取回复全文", { size: "small", onClick: () => loadReply(groupId) })));
    return box;
  }
  if (entry.text) box.append(h("pre", { class: "text-block", text: entry.text }));
  if (entry.error) box.append(callout("warn", "读取回复没有成功", explain(entry.error)));
  const progress = entry.total === undefined ? "" : `已读 ${bytes(entry.end)} / ${bytes(entry.total)}`;
  box.append(h("div", { class: "actions" },
    entry.cursor || !entry.text
      ? button(entry.loading ? "读取中…" : entry.text ? "继续读取" : "重新读取", {
        size: "small", disabled: entry.loading, onClick: () => loadReply(groupId, !!entry.text),
      })
      : null,
    h("span", { class: "hint", text: entry.text ? (entry.cursor ? `还有没读的部分。${progress}` : `已读完。${progress}`) : "" }),
    button("收起", {
      tone: "ghost", size: "small", disabled: entry.loading,
      onClick: () => {
        ui.messagingReplies.delete(groupId);
        renderView();
      },
    })));
  return box;
}

/* ----- Session directory ----- */

function sessionSection(view) {
  const section = h("section", { class: "section" },
    sectionHead("会话", "本机可核验的对话，包括不同项目和无项目对话；运行中的排在前面。发任务要用完整 ID，同名的对话不会被猜测。"));
  section.append(sessionFilters());
  if (view.sessions.error) {
    section.append(callout("warn", "暂时读不到会话目录", explain(view.sessions.error)));
    return section;
  }
  const items = view.sessions.items;
  const form = messagingFilters();
  if (!items.length) {
    section.append(emptyState(Object.values(form).some((value) => value.trim()) ? "没有符合条件的对话" : "目录里还没有对话",
      "目录来自两端客户端的本机会话记录，不要求处在同一项目。"));
    return section;
  }
  section.append(sessionTable(view, items));
  if (view.sessions.cursor) {
    const more = button("加载更多", {
      size: "small",
      onClick: () => {
        ui.messagingSessionPages += 1;
        more.disabled = true;
        loadMessaging();
      },
    });
    more.classList.add("load-more");
    section.append(more);
  }
  section.append(h("ul", { class: "hint-list" },
    h("li", { text: "运行状态：Claude 对话来自它的接收端定时报到；Codex 对话只在有任务要发给它时才检查，平时多显示“状态未知”。“状态未知”不等于已暂停，也不等于不支持。" }),
    h("li", { text: "自动唤醒：给没在运行的对话发任务时，Hub 会自动打开它，可能切换你正在用的窗口。唤醒失败后不会反复尝试，请手动打开那个对话。" }),
    h("li", { text: "通道：“版本核对通过”只说明当前版本和能力对得上，不代表对方在线，也不代表已经实测。" }),
    h("li", { text: "权限是对方日志里最后一次记录的模式，只作展示：发不发消息不看权限，对方执行命令时按它自己的权限。" })));
  return section;
}

function sessionFilters() {
  const form = messagingFilters();
  const reload = () => {
    ui.messagingSessionPages = 1;
    loadMessaging();
  };
  const select = (key, label, options) => {
    const node = h("select", { "aria-label": label },
      options.map(([value, text]) => h("option", { value, selected: form[key] === value, text })));
    node.addEventListener("change", () => {
      form[key] = node.value;
      reload();
    });
    return node;
  };
  const input = h("input", { type: "search", maxlength: 200, placeholder: "名称包含…", "aria-label": "按名称筛选" });
  input.value = form.query;
  input.addEventListener("input", () => {
    form.query = input.value;
  });
  input.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    input.blur();
    reload();
  });
  const projects = [...ui.messagingProjects];
  return h("div", { class: "filters" },
    select("endpoint", "按端筛选", [["", "全部端"], ["codex", "Codex"], ["claude", "Claude"]]),
    select("runtime_status", "按运行状态筛选", [["", "全部状态"], ...Object.entries(RUNTIME_STATUS).map(([value, [text]]) => [value, text])]),
    projects.length > 1 ? select("project_key", "按项目筛选", [["", "全部项目"], ...projects]) : null,
    input,
    button("筛选", { size: "small", iconName: "search", onClick: reload }));
}

function sessionTable(view, items) {
  const names = new Map();
  for (const session of items) {
    const key = `${session.endpoint}\n${session.title || ""}`;
    names.set(key, (names.get(key) || 0) + 1);
  }
  return h("div", { class: "table-wrap" }, h("table", null,
    h("thead", null, h("tr", null, ["对话", "项目", "ID", "运行", "自动唤醒", "通道", "权限（最后记录）", "任务"].map((text) => h("th", { text })))),
    h("tbody", null, items.map((session) => h("tr", { id: `session-${session.session_id}` },
      h("td", { class: "wrap" }, h("div", { class: "row-title" }, endpointChip(session.endpoint), h("strong", { text: session.title || "（未命名）" }),
        names.get(`${session.endpoint}\n${session.title || ""}`) > 1 ? badge("同名", "warn") : null)),
      h("td", { class: "wrap" }, h("span", { class: "path", text: session.project.kind === "projectless" ? "无项目" : session.project.directory || "项目未知" })),
      h("td", { class: "nowrap" }, sessionTag(session.session_id)),
      h("td", { class: "nowrap" }, badge(...(RUNTIME_STATUS[session.runtime_status] || RUNTIME_STATUS.unknown))),
      h("td", null, wakeCell(session)),
      h("td", null, routeCell(session)),
      h("td", { class: "nowrap" }, permissionText(session.permission_observation)),
      h("td", { class: "nowrap" }, taskCounts(view, session)))))));
}

function wakeCell(session) {
  const wake = session.wake || {};
  if (wake.capability !== "verified") return h("span", { class: "muted", text: "不能自动唤醒" });
  if (wake.state === "waking") {
    return [badge("正在唤醒", "info"), wake.started_at ? h("div", { class: "hint", text: `开始于 ${ago(wake.started_at)}` }) : null];
  }
  if (wake.state === "wake_failed") return [badge("上次唤醒失败", "danger"), h("div", { class: "hint", text: "请手动打开这个对话" })];
  if (wake.state && wake.state !== "idle" && wake.state !== "available") return h("span", { class: "muted", text: reasonText(wake.state) });
  return "可以自动唤醒";
}

function routeCell(session) {
  const route = session.native_route || {};
  if (route.qualification !== "verified") return [badge("未核验", "plain"), h("div", { class: "hint", text: "核验前不发送" })];
  const modes = session.delivery_modes || {};
  const ways = [modes.queue ? "排队" : null, modes.insert ? "插入" : null].filter(Boolean).join("、");
  return [badge("版本核对通过", "plain"), h("div", { class: "hint", text: ways ? `可${ways}` : "不能发送" })];
}

/* Disjoint counts from the task list itself; the directory summary is only a fallback. */
function taskCounts(view, session) {
  if (view.tasks.error) {
    const summary = session.queue_summary || {};
    return `未发出 ${summary.waiting || 0} · 等回复 ${summary.awaiting_reply || 0} · 受阻 ${summary.blocked || 0}`;
  }
  const own = view.taskList.filter((task) => task.receiver.session_id === session.session_id && !TASK_ENDED.has(task.state));
  if (!own.length) return h("span", { class: "muted", text: "—" });
  const count = (states) => own.filter((task) => states.has(task.state)).length;
  const parts = [[count(TASK_UNSENT), "未发出"], [count(TASK_SENT), "等回复"], [count(new Set(["unknown"])), "结果不明"]]
    .filter(([value]) => value).map(([value, text]) => `${text} ${value}`);
  return h("div", { class: "lines" }, parts.join(" · "), jumpLink(`queue-${session.session_id}`, "查看队列"));
}

function parseRoute() {
  const parts = location.hash.replace(/^#\/?/, "").split("/");
  ui.route = ROUTES.includes(parts[0]) ? parts[0] : "inbox";
  let param = null;
  if (parts.length > 1 && parts[1]) {
    try {
      param = decodeURIComponent(parts.slice(1).join("/"));
    } catch (_) {
      param = null;
    }
  }
  ui.param = param;
}

async function onRoute() {
  renderChrome();
  renderView();
  byId("view").focus({ preventScroll: true });
  window.scrollTo(0, 0);
  if (ui.connection !== "online") return;
  if ((ui.route === "sources" || ui.route === "archive") && state.selected === null) await loadSelected();
  if (ui.route === "messaging") await loadMessaging();
  if (ui.route === "archive" && ui.param) await openSnapshot(ui.param);
}

async function start() {
  byId("dialog-close").addEventListener("click", () => byId("dialog").close());
  byId("view").addEventListener("focusout", () => {
    setTimeout(() => {
      if (ui.deferredRender && !editing()) renderView();
    }, 0);
  });
  const token = new URLSearchParams(location.hash.slice(1)).get("session");
  if (token) history.replaceState(null, "", "/#/inbox");
  parseRoute();
  window.addEventListener("hashchange", () => {
    // A link inside the dialog (e.g. "到待处理") leaves the page it was opened over.
    if (byId("dialog").open) byId("dialog").close();
    parseRoute();
    onRoute();
  });
  renderChrome();
  renderView();
  try {
    const session = token
      ? await api("/v1/session", { method: "POST", body: { token } })
      : await api("/v1/session");
    ui.csrf = session.csrf;
  } catch (error) {
    ui.lastError = error;
    ui.connection = error.code === "network" ? "offline" : "expired";
    renderChrome();
    renderView();
    return;
  }
  await refresh({ force: true });
  if (ui.route === "sources" || ui.route === "archive" || ui.route === "messaging") await onRoute();
  setInterval(() => {
    if (document.hidden || ui.busy || ui.connection === "expired") return;
    refresh();
    if (ui.route === "messaging") loadMessaging({ quiet: true });
  }, POLL_MS);
  setInterval(updateCountdowns, 1000);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && !ui.busy && ui.connection !== "expired") refresh();
  });
}

start();
