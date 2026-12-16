"use strict";

/*
 * Agent Pigeon panel.
 * Plain DOM APIs only: titles, names, paths and history are always rendered as text.
 * Every decision sends the revision that was displayed; the service rejects stale ones.
 */

const SVG_NS = "http://www.w3.org/2000/svg";
const POLL_MS = 5000;
const ROUTES = ["messaging", "archive", "sources", "service"];
const CORE_VIEWS = new Set(["messaging", "service"]);

const state = {
  loaded: false,
  status: null,
  // Read-only source list from /v1/sources: { items, total, nextCursor } | null (not loaded yet).
  sources: null,
  sourcesError: null,
  archive: null,
  // Messaging: { status, sessions, tasks, chains } | { error } | null (not loaded yet).
  messaging: null,
  serviceDetails: null,
};

const ui = {
  route: "messaging",
  param: null,
  csrf: null,
  connection: "connecting",
  lastError: null,
  busy: 0,
  fingerprint: "",
  forms: new Map(),
  deferredRender: false,
  messagingFingerprint: "",
  // Bumped by every messaging read and every decision; only the newest read may apply.
  messagingSeq: 0,
  // The one messaging read in flight: { seq, quiet, pages, abort, done } | null.
  messagingRead: null,
  serviceRead: null,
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

/* Only reads pass a signal; a decision that was sent is never cancelled from here. */
async function api(path, { method = "GET", body, signal } = {}) {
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
      signal,
    });
  } catch (_) {
    // A read this page dropped itself says nothing about the service being reachable.
    throw new ApiError(signal && signal.aborted ? "aborted" : "network");
  }
  let data = null;
  try {
    data = await response.json();
  } catch (_) {
    if (signal && signal.aborted) throw new ApiError("aborted");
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

function endpointEntries() {
  const list = state.messaging?.status?.endpoints || state.serviceDetails?.status?.endpoints;
  return Array.isArray(list)
    ? list.filter((e) => e.capabilities?.includes("accept_tasks")).map((e) => [e.name, e.display_name])
    : [["codex", "Codex"], ["claude", "Claude"], ["antigravity", "Antigravity"]];
}

const CODE_TEXT = {
  network: "无法连接本机服务。服务可能已关闭；重新启动后请从本机程序重新打开面板。",
  authentication: "面板会话已失效。请从本机程序重新打开面板（例如运行 open 命令）。",
  route_unavailable: "当前服务没有启用这项功能。",
  stale_decision: "页面显示的版本已过期，已重新读取。请核对最新内容后再选择。",
  not_found: "对象已不存在，可能已经处理。已重新读取。",
  invalid_input: "提交内容不符合要求，请刷新后重试。",
  input_too_large: "提交内容过大。",
  service_unavailable: "本机服务暂时无法完成这项操作。",
  target_busy: "目标正在处理其他操作，请稍后重试。",
  insufficient_evidence: "证据不足，无法完成核对。",
  storage_corrupt: "本地存储校验失败。请停止操作并检查备份。",
  storage_unavailable: "本地存储暂时不可用。",
  title_unknown: "当前会话名称无法核验；读取失败不等于未命名。",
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
  // Same wording as the service, kept here for statuses that arrive without a message.
  unsupported_format: "客户端记录格式尚未识别。原文已保留；请查看缺口并等待适配。",
  client_project_unknown: "项目归属证据不足或结构已变化。请重新读取项目归属，不接受手填。",
  client_project_ambiguous: "有多个同名且同项目的会话，无法唯一选择；请在客户端区分名称。",
  metadata_unavailable: "客户端元数据不可读或格式未支持，项目归属保持未知。",
  workspace_metadata_conflict: "工作区字段互相矛盾，暂不能确认所选文件夹。",
  folder_evidence_missing: "缺少所选文件夹的正面证据，不能根据工作目录猜测归属。",
  scratch_metadata_conflict: "临时工作区字段不符合已验证结构，不能推断为无项目。",
  git_root_mismatch: "Git 根与所选文件夹不一致，此工作区形态尚未验证。",
  multiple_project_roots: "项目包含多个目录，尚不能唯一确定接续范围。",
  identity_metadata_ambiguous: "发现多个身份映射，暂不能确定唯一的桌面任务。",
  nonlocal_source: "此会话未被确认为受支持的本机会话。",
  schema_mismatch: "记录格式与已验证的不一致，结果保持未知。",
  message_too_large: "消息超过单次上限。请改为引用原文。",
  reply_cursor_invalid: "续读位置无效，或回复已经变化。请重新读取。",
  revision_conflict: "页面显示的版本已过期，已重新读取。请核对最新状态后再操作。",
  already_submitted: "这条任务已经发出或已经处理过，不能再取消。已重新读取。",
  invalid_action: "这条任务现在不能放弃（可能已经拿到回复或已经结束）。已重新读取。",
  cursor_snapshot_changed: "列表在读取期间有变化，已重新读取。",
  invalid_cursor: "续读位置无效，已重新读取。",
  session_inventory_unavailable: "这次没能读全客户端的会话清单，结果暂时未知，不等于没有会话。稍后会自动重读。",
  retired_api: "这个接口已经停用。",
  message_observer_unavailable: "后台调度这次出错，会自动重试；已发出的任务不会因此重发。",
};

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

/* ---------- Formatting ---------- */

const endpointName = (endpoint) => endpointEntries().find(([key]) => key === endpoint)?.[1] || endpoint || "未知端";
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

async function loadCore() {
  return { status: await api("/v1/status") };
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
  const fingerprint = JSON.stringify(data.status);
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

/* ---------- Chrome ---------- */

function renderChrome() {
  for (const link of document.querySelectorAll("nav a")) {
    if (link.dataset.route === ui.route) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  document.title = "Agent Pigeon";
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
    offline: ["无法连接本机服务", "服务可能已关闭。重新启动服务后，请从本机程序重新打开面板（例如运行 open 命令）。"],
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
  messaging: viewMessaging,
  archive: viewArchive,
  sources: viewSources,
  service: viewService,
};

function renderView() {
  ui.deferredRender = false;
  byId("view").replaceChildren((VIEWS[ui.route] || viewMessaging)());
}

/* ---------- Sources ---------- */

const SOURCE_PAGE_LIMIT = 50;

// snapshot_state from GET /v1/sources. "present" only means the ledger row exists.
const SNAPSHOT_STATE = {
  none: ["尚无快照", "plain"],
  present: ["有快照", "ok"],
  pruned: ["快照已清理", "plain"],
  missing: ["快照记录缺失", "danger"],
};

/*
 * GET /v1/sources pages in source_key order and never captures or scans. A list that changed
 * between pages answers 409 cursor_snapshot_changed: read again from the first page instead of
 * splicing stale pages. Until next_cursor is null the list is partial, and the page says so.
 */
async function loadSources({ more = false } = {}) {
  const current = state.sources;
  const cursor = more && current ? current.nextCursor : null;
  if (more && !cursor) return;
  try {
    const page = await api(`/v1/sources?limit=${SOURCE_PAGE_LIMIT}${cursor ? `&cursor=${enc(cursor)}` : ""}`);
    state.sources = {
      items: cursor ? [...current.items, ...page.sources] : page.sources,
      total: page.total,
      nextCursor: page.next_cursor || null,
    };
    state.sourcesError = null;
  } catch (error) {
    if (error.code === "authentication" || error.code === "network") noteFailure(error);
    if (cursor && error.code === "cursor_snapshot_changed") {
      toast(codeText(error.code), "info");
      state.sources = null;
      return loadSources();
    }
    state.sourcesError = error;
  }
  if (ui.route === "sources" || ui.route === "archive") renderView();
}

function viewSources() {
  const page = h("div", { class: "page" },
    pageHead("来源", "本机已保存原文的对话来源，只读。读取对方上下文时按需保存，不做后台归档采集。",
      refreshButton(() => loadSources())));
  const banner = connectionBanner();
  if (banner) page.append(banner);
  page.append(h("section", { class: "section" },
    sourceList(() => true, "还没有来源", "读取对方上下文时会按需保存原文，之后会列在这里。")));
  return page;
}

/* The sources read so far that pass `filter`, plus where the list stands. */
function sourceList(filter, emptyTitle, emptyText) {
  const data = state.sources;
  const wrap = h("div", { class: "source-list" });
  if (state.sourcesError) wrap.append(callout("warn", "读取未完成", explain(state.sourcesError)));
  if (!data) {
    if (!state.sourcesError) wrap.append(h("p", { class: "muted", text: "正在读取…" }));
    return wrap;
  }
  const items = data.items.filter(filter);
  if (items.length) wrap.append(h("ul", { class: "rows" }, items.map(sourceRow)));
  else if (!data.nextCursor) wrap.append(emptyState(emptyTitle, emptyText));
  if (data.nextCursor) {
    wrap.append(h("div", { class: "actions" },
      h("span", { class: "hint", text: `已读取 ${number(data.items.length)} 个，共 ${number(data.total)} 个来源，还没有读完。` }),
      button("继续读取", {
        size: "small",
        onClick: async (event) => {
          event.currentTarget.disabled = true;
          await loadSources({ more: true });
        },
      })));
  } else {
    wrap.append(h("p", { class: "hint", text: `共 ${number(data.total)} 个来源，已全部读取。` }));
  }
  return wrap;
}

function captureText(item) {
  // capture_mode is a historical value; nothing is captured in the background any more.
  return item.capture_mode === "continuous" ? "按需读取（原为持续采集，已停）" : "按需读取";
}

function sourceRow(item) {
  const source = item.source || {};
  const [stateLabel, stateTone] = SNAPSHOT_STATE[item.snapshot_state] || [`快照状态：${item.snapshot_state}`, "warn"];
  const openable = item.snapshot_state === "present" && !!item.latest_snapshot;
  return h("li", { class: "row" },
    h("div", { class: "row-main" },
      h("div", { class: "row-title" }, endpointChip(source.endpoint), h("strong", { text: source.title || "（未命名）" }),
        openable ? null : badge(stateLabel, stateTone),
        item.last_error ? badge("读取出错", "danger") : null),
      h("div", { class: "row-sub" }, "会话 ", idTag(source.session_id),
        ` · ${source.source_format || "格式未知"} · ${captureText(item)}`),
      source.project ? h("div", { class: "row-sub" }, "项目 ", h("span", { class: "path", text: source.project })) : null,
      h("div", { class: "row-sub", text: `最近保存 ${when(item.last_captured_at)} · 最近核对 ${ago(item.last_checked)}` }),
      item.last_error ? h("div", { class: "row-sub warn-text", text: codeText(item.last_error) }) : null),
    h("div", { class: "row-side" },
      openable
        ? h("a", { class: "btn secondary small", href: `#/archive/${enc(item.latest_snapshot)}` }, icon("archive"), "查看原文")
        : h("span", { class: "hint", text: stateLabel })));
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
  const page = h("div", { class: "page" }, pageHead("原文", "选择一个来源的最新快照，查看原始记录、检索原文或核对缺口。"));
  const banner = connectionBanner();
  if (banner) page.append(banner);
  page.append(sourceList((item) => item.snapshot_state === "present" && !!item.latest_snapshot,
    "还没有可查看的快照", "读取对方上下文时会按需保存快照，之后会列在这里。"));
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
    h("p", { class: "hint", text: "校验只说明归档完整性，与对方是否收到、模型是否理解无关。" }),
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

// Shared capabilities reported by /v1/status. Retired ones are always false and not listed.
const CAPABILITY_ROWS = [
  ["messaging_dispatch", "传话", "本机对话之间发任务、收回复。"],
  ["message_context", "读对方上下文", "按需保存并读取对方对话的原文。"],
  ["archive_read", "原文读取", "打开已保存的快照和 ach:// 原文指针。"],
  ["archive_search", "原文检索", "在固定快照里按原文字串检索。"],
  ["hidden_reply_wake", "隐藏回复通知", "服务和自有钩子配置可用；不保证每个对话都已加载或都能被唤醒。"],
];

const RUN_COMMAND = "& $ProjectPython -B -X utf8 scripts/run_hub.py";

function cancelServiceRead() {
  if (!ui.serviceRead) return;
  const read = ui.serviceRead;
  ui.serviceRead = null;
  read.abort.abort();
}

// Status has its own cache; changing tabs never turns a partial reply into a task list.
function loadServiceStatus() {
  if (ui.serviceRead) return ui.serviceRead.done;
  const read = { abort: new AbortController(), done: null };
  ui.serviceRead = read;
  read.done = api("/v2/messaging/status", { signal: read.abort.signal }).then(
    (status) => ({ status }), (error) => ({ error })
  ).then((model) => {
    if (ui.serviceRead !== read || ui.route !== "service") return;
    const changed = !!model.error || JSON.stringify(model) !== JSON.stringify(state.serviceDetails);
    state.serviceDetails = model;
    if (model.error && ["authentication", "network"].includes(model.error.code)) noteFailure(model.error);
    else if (changed) renderView();
  }).finally(() => {
    if (ui.serviceRead === read) ui.serviceRead = null;
  });
  return read.done;
}

function viewService() {
  const status = state.status;
  const page = h("div", { class: "page" },
    pageHead("服务", "本机服务、数据目录、功能和常用命令。", refreshButton(() =>
      Promise.all([refresh({ force: true }), loadServiceStatus()]))));
  const banner = connectionBanner();
  if (banner) page.append(banner);
  if (!status) return page;
  const store = status.store_directory;
  const generation = status.generation === null || status.generation === undefined ? "—" : String(status.generation);
  page.append(h("section", { class: "section" }, sectionHead(status.product_name || "Agent Pigeon"),
    h("div", { class: "card" }, h("dl", { class: "facts" },
      fact("连接", ui.connection === "online" ? "已连接（只监听本机）" : "未连接"),
      fact("数据目录", store ? h("span", { class: "id" }, h("span", { class: "path", text: store }), copyButton(store, "复制数据目录")) : "未提供"),
      fact("服务实例", idTag(status.instance_id)),
      fact("存储 ID", idTag(status.store_id)),
      fact("状态版本", generation),
      fact("兼容资格", status.compatibility_generation ? idTag(status.compatibility_generation) : "未提供"),
      fact("后台归档采集", status.background_capture ? "开启" : "已停（读取时按需保存）")))));
  const capabilities = status.capabilities || {};
  page.append(h("section", { class: "section" }, sectionHead("功能", "服务报告的功能是否可用。"),
    h("ul", { class: "rows" }, CAPABILITY_ROWS.map(([key, title, detail]) => h("li", { class: "row" },
      h("div", { class: "row-main" }, h("div", { class: "row-title" }, h("strong", { text: title })), h("div", { class: "row-sub", text: detail })),
      capabilities[key] === true ? badge("可用", "ok") : capabilities[key] === false ? badge("不可用", "plain") : badge("服务没有提供", "warn"))))));
  page.append(endpointSection(), upgradeSection(), commandSection());
  return page;
}

/* Registered endpoints come from /v2/messaging/status. A declared capability is not proof that
 * the client can send or receive right now; the current state comes from upgrade.endpoints. */
const SUPPORT_LEVEL = {
  context_read_only: ["只读回看", "info"],
  online_messaging: ["完整在线传话", "ok"],
  messaging_with_wake: ["完整传话（含唤醒）", "ok"],
};

const ENDPOINT_CAPABILITY = {
  context_read: "读原文",
  originate_tasks: "发任务",
  accept_tasks: "收任务",
  observe_replies: "认出回复",
  wake: "唤醒对话",
  hidden_reply_notice: "隐藏的回复通知",
  human_events: "识别本人输入",
  managed_install: "自动安装",
  compatibility: "版本核对",
};

const ENDPOINT_STATE = {
  ready: ["正常", "ok"],
  maintenance: ["维护中", "danger"],
};

function endpointSection() {
  const section = h("section", { class: "section" },
    sectionHead("已登记的端", "代码里登记了哪些端，各自声明了哪些能力。声明了不等于此刻可用：此刻能不能收发，看每一行的「当前状态」。"));
  const model = state.serviceDetails;
  if (!model) {
    section.append(h("p", { class: "muted", text: "正在读取…" }));
    return section;
  }
  if (model.error) {
    section.append(callout("warn", "读取未完成", explain(model.error)));
    return section;
  }
  const endpoints = model.status.endpoints;
  if (!Array.isArray(endpoints)) {
    section.append(h("p", { class: "muted", text: "服务没有提供端的清单。" }));
    return section;
  }
  const current = (model.status.upgrade && model.status.upgrade.endpoints) || {};
  const scopes = model.status.session_scope || {};
  section.append(h("ul", { class: "rows" }, endpoints.map((item) =>
    endpointRow(item, current[item.name], scopes[item.name]))));
  section.append(h("p", { class: "hint" }, "逐项检查一个端：", h("code", { text: `${RUN_COMMAND} endpoint check <名称>` })));
  return section;
}

function endpointRow(item, current, scope) {
  const capabilities = Array.isArray(item.capabilities) ? item.capabilities : [];
  const [level, tone] = SUPPORT_LEVEL[item.support_level] || ["部分能力", "plain"];
  const messaging = capabilities.includes("accept_tasks") || capabilities.includes("originate_tasks");
  const declared = capabilities.map((name) => ENDPOINT_CAPABILITY[name] || codeText(name)).join("、");
  return h("li", { class: "row" },
    h("div", { class: "row-main" },
      h("div", { class: "row-title" }, badge(level, tone), h("strong", { text: item.display_name || item.name }),
        h("code", { class: "field-name", text: item.name })),
      h("div", { class: "row-sub", text: `声明的能力：${declared || "没有"}` }),
      scope?.mode === "registered_ids" ? h("div", { class: "row-sub",
        text: `当前 Hub 已登记 ${scope.registered_count} 个会话。已有 ID 可重复使用，新 ID 需单独登记。`,
      }) : scope?.mode === "disabled"
        ? h("div", { class: "row-sub", text: "此 Hub 尚未启用该端的会话访问。" })
        : scope?.mode === "local_discovery"
        ? h("div", { class: "row-sub", text: "自动发现并核验本机对话，无需逐个登记。" }) : null,
      h("div", { class: "row-sub" }, "当前状态：", endpointNow(current, messaging))));
}

function endpointNow(current, messaging) {
  if (!current) return h("span", { class: "muted", text: messaging ? "服务没有提供" : "只读，不收发" });
  const part = (label, value) => {
    const [text, tone] = ENDPOINT_STATE[value] || [value ? codeText(value) : "服务没有提供", value ? "plain" : "warn"];
    return [label, badge(text, tone)];
  };
  return [part("身份 ", current.identity), " · ", part("接收 ", current.receive), " · ", part("唤醒 ", current.wake),
    current.reason ? h("span", { class: "hint", text: ` · ${codeText(current.reason)}` }) : null];
}

/* The upgrade/installation facts come from /v2/messaging/status, read when this page opens. */
function upgradeSection() {
  const section = h("section", { class: "section" },
    sectionHead("升级与暂停", "客户端升级后的自动核对和暂停原因。安装情况和详细排查在「传话」页。",
      h("a", { class: "btn secondary small", href: "#/messaging" }, "到传话页")));
  const model = state.serviceDetails;
  if (!model) {
    section.append(h("p", { class: "muted", text: "正在读取…" }));
    return section;
  }
  if (model.error) {
    section.append(callout("warn", "读取未完成", explain(model.error)));
    return section;
  }
  section.append(upgradeBlock(model.status.upgrade) || h("p", { class: "muted", text: "没有需要处理的升级或暂停。" }));
  return section;
}

function commandLine(text) {
  return h("div", { class: "command-line" }, h("pre", { class: "command", text }), copyButton(text, "复制命令"));
}

function commandSection() {
  return h("section", { class: "section" },
    sectionHead("常用命令", "在仓库目录下的 PowerShell 里运行。$ProjectPython 指本项目所选环境里 Python 的绝对路径（见 README），不要换成全局 Python。"),
    h("div", { class: "card" },
      h("p", { text: "查看安装和服务状态：" }),
      commandLine(`${RUN_COMMAND} status`),
      h("p", { text: "核对安装和兼容资格：" }),
      commandLine(`${RUN_COMMAND} check`),
      h("p", { text: "只读检查正在运行的服务：" }),
      commandLine(`${RUN_COMMAND} doctor`),
      h("p", { text: "重新打开这个面板：" }),
      commandLine(`${RUN_COMMAND} open`)));
}

/* ---------- Startup ---------- */

/* ---------- Messaging ---------- */

/*
 * Installing Agent Pigeon for a project is the consent: its conversations message each other directly,
 * with no join, binding or confirmation step here. The panel shows the directory, the queues
 * and whole-round replies, and offers only the service's two decisions: cancel an unsent
 * task, abandon an issued one. Chains are recorded but no longer limited. A verified route, a configured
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
  // Only tasks paused by the retired per-chain cap; startup puts the verifiable ones back in queue.
  budget_paused: ["旧版额度暂停", "warn"],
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
  antigravity_sidecar_offline: "未连接接收组件，请核对 MCP 与 Sidecar 的账本和配置路径",
  antigravity_sidecar_scope_mismatch: "接收组件与服务登记的会话范围不一致",
  relay_read_reply_only: "此通道通过原请求读取回复",
  antigravity_observation_waiting: "正在等待客户端记录稳定",
  fifo_wait: "前面还有发给这个对话的任务，按顺序等待",
  ordering_barrier: "前面有一条结果不明的任务，后面的先不发",
  receiver_busy_queued: "对方正在处理消息，等它处理完再发",
  waking: "正在自动唤醒对方，窗口可能会切过去",
  wake_failed: "自动唤醒没有成功，请手动打开这个对话",
  wake_unavailable: "这个对话不能自动唤醒，请手动打开它",
  runtime_status_unknown: "读不到对方现在是否在运行，先不发",
  native_route_unverified: "这个对话的原生通道还没核验，先不发",
  delivery_mode_unavailable: "对方不支持这种发送方式",
  chain_budget_exhausted: "旧版次数上限留下的暂停。新版启动时会把核对无误的放回原队列；还留在这里的不会自动发出，不需要可以取消",
  human_origin_unverified: "读不出这条消息是不是你亲自发的",
  human_observer_unavailable: "人工消息的扫描本身出错了",
  human_message_id_unverified: "这条人工消息缺少可用的消息 ID",
  origin_chain_ambiguous: "来源不能唯一归到一条任务链，不会发出",
  runtime_generation_changed: "对话已换代（例如清空过），任务停止",
  outside_installed_project: "旧版服务限制了项目范围，请核对服务版本",
  messaging_not_enabled: "传话尚未启用",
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
  sender_abandoned: "发送方已放弃；不撤回，Hub 不再等它的回复",
  sender_abandon_requires_unknown: "发送方只能放弃自己结果不明的任务",
  native_round_aborted: "对方这次处理已中止，Hub 结束等待；不重发，原回执保留",
  native_round_api_error: "对方这次处理因接口报错中断，Hub 结束等待；不重发，原回执保留",
};

// Ended by the receiver's own interruption evidence, not by anyone's 放弃.
const TASK_INTERRUPTED = {
  native_round_aborted: ["对方处理已中止", "plain"],
  native_round_api_error: ["对方处理报错中断", "plain"],
};
const possiblyInterrupted = (task) => task.state === "awaiting_reply" && task.interruption_hint === "possible";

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
  code_changed: "程序代码改过了，要复查后重启",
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
  unavailable: ["扫描出错", "warn"],
};

const INSTALL_PART = { service: "后台服务", codex: "Codex 配置", claude: "Claude 配置" };

const CHAIN_STATE = {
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
async function loadSessionPages(filters, pages, signal) {
  for (let attempt = 0; ; attempt += 1) {
    const items = [];
    let cursor = null;
    let read = 0;
    try {
      do {
        const params = new URLSearchParams({ limit: "20" });
        for (const [key, value] of Object.entries(filters)) if (value.trim()) params.set(key, value.trim());
        if (cursor) params.set("cursor", cursor);
        const data = await api(`/v2/messaging/sessions?${params}`, { signal });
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
async function loadTaskPages(signal, onPage) {
  for (let attempt = 0; ; attempt += 1) {
    const items = [];
    let cursor = null;
    let read = 0;
    onPage(read);
    try {
      do {
        const data = await api(`/v2/messaging/tasks?limit=${TASK_PAGE_LIMIT}${cursor ? `&cursor=${enc(cursor)}` : ""}`, { signal });
        for (const queue of data.receiver_queues) items.push(...queue.tasks);
        cursor = data.next_cursor;
        read += 1;
        onPage(read);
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

/*
 * At most one read runs at a time. A poll joins the read in flight, because restarting it every
 * few seconds could keep a long list from ever finishing. Anything the user asks for replaces it.
 */
function loadMessaging({ quiet = false } = {}) {
  if (quiet && ui.messagingRead) return ui.messagingRead.done;
  cancelMessagingRead();
  const read = { seq: ++ui.messagingSeq, quiet, pages: 0, abort: new AbortController(), done: null };
  ui.messagingRead = read;
  showMessagingRead();
  read.done = readMessaging(read).finally(() => {
    read.abort.abort(); // one list failing can end the read while the others are still being fetched
    if (ui.messagingRead !== read) return;
    ui.messagingRead = null;
    showMessagingRead();
  });
  return read.done;
}

/* Stops waiting for a read. The service may still finish what it already received. */
function cancelMessagingRead() {
  const read = ui.messagingRead;
  if (!read) return;
  ui.messagingRead = null;
  read.abort.abort();
  showMessagingRead();
}

/* Polls stay silent; only a read the user is waiting for shows how far it got. */
function messagingReadText() {
  const read = ui.messagingRead;
  if (!read || read.quiet) return "";
  return read.pages ? `正在读取，任务列表已读 ${read.pages} 页…` : "正在读取…";
}

/* Pages update this one line; the page itself is drawn once, when the read ends. */
function showMessagingRead() {
  const note = byId("messaging-read");
  if (!note) return;
  const text = messagingReadText();
  if (text) note.textContent = text;
  note.hidden = !text;
}

async function readMessaging(read) {
  const { seq, quiet, abort: { signal } } = read;
  const stale = () => signal.aborted || seq !== ui.messagingSeq;
  const onPage = (pages) => {
    read.pages = pages;
    if (ui.messagingRead === read) showMessagingRead();
  };
  // Each list fails on its own; an unreadable list is shown as unreadable, never as empty.
  const part = (promise) => promise.catch((error) => {
    if (["authentication", "network", "aborted"].includes(error.code)) throw error;
    return { error };
  });
  let next;
  try {
    const [status, sessions, tasks, chains] = await Promise.all([
      api("/v2/messaging/status", { signal }),
      part(loadSessionPages({ ...messagingFilters() }, ui.messagingSessionPages, signal)),
      part(loadTaskPages(signal, onPage)),
      part(api("/v2/messaging/chains", { signal }).then((data) => ({ items: data.chains }))),
    ]);
    next = { status, sessions, tasks, chains };
  } catch (error) {
    // A slower, older read must not overwrite what a newer read or a decision already showed.
    if (stale()) return;
    if (error.code === "authentication" || error.code === "network") {
      state.messaging = { error };
      ui.messagingFingerprint = null;
      noteFailure(error);
      return;
    }
    next = { error };
  }
  if (stale()) return;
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
  cancelMessagingRead();
  const ok = await act(scope, task, { success });
  if (ui.route === "messaging") await loadMessaging();
  if (ui.route === "service") {
    cancelServiceRead();
    await loadServiceStatus();
  }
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
  const requested = task.delivery_mode === "insert" ? "插入" : "排队";
  const observed = task.effective_mode === "insert" ? "已插入" : "空闲时接收";
  return h("span", { class: "chip", text: task.effective_mode
    ? `请求${requested} · ${observed}` : `请求${requested}` });
}

const READ_STATE = {
  complete: ["发送方已取到末页", "ok"],
  partial: ["发送方已取部分", "info"],
  unread: ["发送方尚未读取", "plain"],
  untracked: ["无读取记录", "plain"],
};

function replyProgress(task) {
  const read = READ_STATE[task.reply_read_state];
  const readOnly = task.reply_notice_mode === "read_only"
    && ["not_needed", "pending", "blocked"].includes(task.reply_notice_state);
  const notice = readOnly ? ["按原请求读取", "plain"]
    : NOTICE_STATE[task.reply_notice_state] || [task.reply_notice_state, "plain"];
  return [read ? [" · ", badge(...read)] : null, " · ", badge(...notice)];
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
 * Messaging itself happens in the connected clients. This page is for
 * troubleshooting: problems first, then the details needed to understand them.
 */
function viewMessaging() {
  const page = h("div", { class: "page" },
    pageHead("传话", "查看投递、处理、回复和读取进度。遇到结果不明时请跟随原请求，避免重复发出。",
      // Quick clicks do not pile up, but after a moment a slow read can be replaced.
      refreshButton(() => Promise.race([loadMessaging(), new Promise((resolve) => setTimeout(resolve, 3000))]))));
  const banner = connectionBanner();
  if (banner) page.append(banner);
  if (ui.connection !== "online") {
    page.append(emptyState("暂时读不到传话状态", explain(ui.lastError)));
    return page;
  }
  const model = state.messaging;
  const reading = messagingReadText();
  page.append(h("p", { class: "loading", id: "messaging-read", hidden: !reading && !!model, text: reading || "正在读取…" }));
  if (!model) return page;
  if (model.error) {
    page.append(emptyState("暂时读不到传话状态", explain(model.error)));
    return page;
  }
  const enabled = model.status.messaging_enabled ?? !!model.status.installed_projects.length;
  if (!enabled) {
    page.append(emptyState("还没有安装", "按 README 用 enable 命令完成安装后，本机不同项目和无项目的对话都可以互发。"));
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
  "fifo_wait", "receiver_busy_queued", "waking", "ordering_barrier",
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
        `${endpointName(name)}：`,
        value.identity === "maintenance" ? "此端收发暂停" : "发往此端的消息或唤醒暂停",
        " · ", codeText(value.reason || "native_route_unverified")))),
      h("p", { text: "其他可用的通道照常工作。原回执和已有回复保留，已经发出的消息不会重发。" }),
      upgrade.summary ? copyTextButton(upgrade.summary, "复制摘要") : null);
    block.id = "upgrade-pause";
    return block;
  }
  if (upgrade.state !== "paused") {
    return callout("info", "正式资格还没配置，不会发出任务",
      "按启用步骤核对客户端版本、写入资格之后才会开始投递。读取原文和已有回复不受影响。");
  }
  const reason = UPGRADE_REASON[upgrade.reason] || codeText(upgrade.reason || "unknown");
  const rows = (list) => h("ul", { class: "lines" }, (list || []).map((item) => h("li", null,
    h("strong", { text: item.component }), " ", item.version || "（无版本号）", " · ",
    h("span", { class: "path", text: item.path }))));
  const block = callout("danger", `已暂停发出新任务：${reason}`,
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
    sectionHead("需要留意的问题", "只列升级后暂停、没发出、结果不明、唤醒失败和通知没送到这类情况；正常排队和等回复不算。"));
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
  if (!Object.values(configured).some(Boolean)) {
    issues.push({ label: "未打开", tone: "warn", title: "尚无已配置的原生通道", text: "通道默认关闭，核对版本后才会打开。在此之前任务只会排队，不会真的发给任何对话。" });
  }
  for (const warning of view.status.warnings || []) issues.push({ label: "出错", tone: "danger", title: "后台处理出错", text: codeText(warning) });
  for (const [label, part] of [["会话目录", view.sessions], ["任务", view.tasks], ["任务链", view.chains]]) {
    if (part.error) issues.push({ label: "读不到", tone: "warn", title: `读不到${label}`, text: explain(part.error) });
  }
  for (const [name, fact] of Object.entries(view.status.upgrade?.endpoints || {})) {
    if (configured[name] && fact.reason === "antigravity_sidecar_offline") {
      issues.push({ label: "接收组件离线", tone: "warn", title: `${endpointName(name)} 等待连接`,
        text: "请保持应用运行，并确认 MCP 和 Sidecar 的 --store、--config 都指向当前 Hub。不要重发待处理的消息。" });
    }
  }
  const installation = view.status.installation;
  if (installation && installation.state === "partial") {
    const missing = Object.entries(installation.parts || {}).filter(([, done]) => !done).map(([part]) => INSTALL_PART[part] || part);
    issues.push({ label: "没装全", tone: "warn", title: "只装了一部分",
      text: `还缺：${missing.join("、") || "（未列出）"}。装全之前，缺的那一端收不到也发不出任务。` });
  }
  // Diagnostics only: the human-message scan no longer holds back any permit.
  const scan = view.status.human_message_scan;
  if (scan && (scan.state === "blocked" || scan.state === "unavailable" || (scan.issues || []).length)) {
    const where = (scan.issues || []).map((item) => {
      const session = view.peers.get(item.session_id);
      return `${session ? sessionName(session) : item.session_id}：${reasonText(item.code)}`;
    });
    if (scan.state === "unavailable") where.unshift(reasonText(scan.reason || "human_observer_unavailable"));
    issues.push({ label: "读取受阻", tone: "info", title: "有对话里的人工消息没读成",
      text: [where.join("；") || "原因未列出", view.status.budget_policy?.mode === "unlimited"
        ? "这只影响人工消息记录，收发照常。"
        : "请在服务状态中查看当前的次数规则。"].join("。") });
  }
  // Left over from the retired per-chain cap: tasks startup could not put back in queue.
  for (const chain of view.chains.items || []) {
    if (!chain.paused_intents) continue;
    const root = view.peers.get(chain.root_session);
    issues.push({ label: "旧版暂停", tone: "warn", target: `chain-${chain.chain_id}`,
      title: `${root ? sessionName(root) : "一个对话"}发起的任务链还有 ${chain.paused_intents} 条旧版按次数暂停的任务`,
      text: view.status.budget_policy?.mode === "unlimited"
        ? "服务启动时没能核对上，所以没有放回队列，不会自动发出。不需要的话，可以在队列里取消。"
        : "这些任务仍在等待发送许可。不限次数的服务启动时会把核对无误的任务放回原队列。你也可以在队列里取消。" });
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
    } else if (possiblyInterrupted(task)) {
      issues.push({ label: "可能中断", tone: "warn", target: `task-${task.request_id}`,
        title: `${name(task.sender)}发给${name(task.receiver)}的一条任务，对方处理可能被打断了`,
        text: "Hub 仍在等它的回复，只凭这个迹象不会结束等待；它结束前，后面用排队方式发给这个对话的任务会等它。可以先打开对方对话看看，再决定是否放弃。" });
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
          ? "已接入的本机对话，可跨项目或没有项目"
          : h("div", { class: "lines" }, status.installed_projects.map((dir) => h("span", { class: "path", text: dir })))),
        fact("安装", [stateFact(INSTALL_STATE, installation && installation.state), parts ? h("span", { class: "hint", text: ` ${parts}` }) : null]),
        fact("后台服务", status.service
          ? h("span", null, badge("运行中", "ok"), " ", idTag(status.service.instance_id))
          : h("span", { class: "muted", text: "服务没有提供" })),
        fact("原生通道配置", endpointEntries().map(([endpoint], index) => [index ? " · " : "",
          `${endpointName(endpoint)}：${configured[endpoint] ? "已配置" : "未配置"}`])),
        fact("版本核对", upgrade
          ? (upgrade.state === "ready" ? badge("已核对", "ok")
            : upgrade.state === "paused" ? badge("升级后暂停", "danger") : badge("资格未配置", "plain"))
          : h("span", { class: "muted", text: "服务没有提供" })),
        fact("次数规则", !status.budget_policy ? h("span", { class: "muted", text: "服务没有提供" })
          : status.budget_policy.mode === "unlimited" ? "不限次数；每条请求只派发一次，不自动重试"
            : status.budget_policy.mode === "reset_to_12" ? "旧版按次数限制" : codeText(status.budget_policy.mode || "unknown")),
        fact("人工消息读取", [stateFact(SCAN_STATE, scan && scan.state),
          scan && scan.last_scan_at ? h("span", { class: "hint", text: ` 上次 ${ago(scan.last_scan_at)}` }) : null]),
        fact("待发的结果通知", `${number(status.pending_notifications)} 条`)),
      h("ul", { class: "hint-list" },
        h("li", { text: "“已配置”只说明配置文件里打开了这个端的通道，不代表对方在线，也不代表已经实测。能不能发给某个对话，看会话目录的“通道”一栏。" }),
        h("li", { text: "“已安装”只说明配置已经写好，不代表每个对话都已加载；对话要在重开后才会加载。" }),
        h("li", { text: "给没在运行的对话发任务时，Hub 会自动打开那个对话，可能把你正在用的窗口切过去。" }),
        h("li", { text: "回复到了以后，Hub 会通知原发送方一次，这可能让它自动多处理一次。" }),
        status.budget_policy?.mode === "unlimited"
          ? h("li", { text: "人工消息读取只用于排查，读取异常时收发照常。" }) : null)));
}

/* ----- Task chains ----- */

function chainSection(view) {
  const section = h("section", { class: "section" },
    sectionHead("任务链", "任务链记录发起对话和后续转派。下方按已签发的发送许可计数，送达情况可在各条任务的回执中查看。"));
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

/* Counts only: `used` is the number of permits issued on the chain; nothing limits it. */
function chainBudgetText(chain) {
  return `链上已签发 ${chain.used} 次许可`;
}

/* The old epoch/reset fields stay in the API as history and are not shown. */
function chainRow(view, chain) {
  const [label, tone] = CHAIN_STATE[chain.state] || [chain.state, "plain"];
  const root = view.peers.get(chain.root_session);
  return h("li", { class: "row", id: `chain-${chain.chain_id}` },
    h("div", { class: "row-main" },
      h("div", { class: "row-title" }, badge(label, tone),
        root ? endpointChip(root.endpoint) : null,
        h("strong", { text: root ? `${sessionName(root)}发起` : "发起的对话不在当前列表" })),
      h("div", { class: "row-sub" },
        `已签发 ${chain.used} 次许可 · 等待发出 ${chain.reserved} 条 · 未结束 ${chain.pending} 条`,
        chain.paused_intents ? ` · 旧版暂停 ${chain.paused_intents} 条` : "",
        " · 链 ", idTag(chain.chain_id))));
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
  section.append(h("p", { class: "hint", text: "取消只用于还没发出的任务。放弃用于已发出、还没拿到回复的任务：只解除 Hub 的阻塞，不撤回可能已经送出的消息；原回执保留，但不再等它的回复。" }));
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
        " 可能已经送出，也可能没有，Hub 不会重发。为免顺序错乱，后面发给这个对话的任务先不发。要让它们继续，可以放弃那一条：不会撤回消息。")));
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
  const [label, tone] = task.state === "abandoned" && task.reason === "sender_abandoned" ? ["发送方已放弃", "plain"]
    : task.state === "abandoned" && TASK_INTERRUPTED[task.reason] ? TASK_INTERRUPTED[task.reason]
    : TASK_STATE[task.state] || [task.state, "plain"];
  const sender = view.peers.get(task.sender.session_id) || task.sender;
  const sub = [
    task.ordering_barrier && !TASK_ENDED.has(task.state)
      ? `等待前一条结果：${task.ordering_barrier}（结果不明；${reasonText(task.ordering_barrier_reason || "unknown")}）`
      : task.reason ? reasonText(task.reason) : null,
    task.queue_position ? `排第 ${task.queue_position} 位` : null,
    task.delivery_status === "confirmed" ? "原生已收件"
      : task.delivery_status === "unconfirmed" ? "送达未确认" : null,
    task.execution_status === "observed" ? "已观察到处理活动"
      : task.execution_status === "unconfirmed" && task.delivery_status === "confirmed" ? "尚未确认处理" : null,
    task.budget ? chainBudgetText(task.budget) : null,
    task.submitted_at ? `签发许可于 ${ago(task.submitted_at)}` : `创建于 ${ago(task.created_at)}`,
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
    main.append(h("div", { class: "row-sub" }, jumpLink(`reply-${task.reply_group_id}`, task.reply_state === "available_shared" ? "查看共用回复" : "查看回复"),
      replyProgress(task)));
  }
  if (possiblyInterrupted(task)) {
    main.append(callout("warn", "对方这次处理可能被打断了",
      "Hub 仍在等它的回复，只凭这个迹象不会结束等待。可以先打开对方对话看看：如果那次处理确实没有接着做完，再决定是否放弃。放弃不撤回可能已送出的消息。"));
  }
  if (task.state === "abandoned" && TASK_INTERRUPTED[task.reason]) {
    main.append(h("div", { class: "row-sub", text: "Hub 按对方这次处理本身的中断记录结束了等待，不跟到续跑或重试后的新处理里去取回复。需要的话，请看对方对话里后来的结果。" }));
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
      onClick: () => confirmInline(host, "取消后这条任务不再发出。", "确认取消",
        () => messagingAct(row, () => api(`/v2/messaging/tasks/${enc(task.request_id)}/cancel`, {
          method: "POST", body: { revision: task.revision },
        }), "已取消。")),
    }));
  } else if (task.reply_state === "pending") {
    host.append(button("放弃", {
      tone: "ghost", size: "small",
      onClick: () => confirmInline(host,
        "放弃后，Hub 不再等这条任务的回复，后面发给这个对话的任务可以继续。可能已经送出的消息不会撤回。",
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
  return h("li", { class: "row" },
    h("div", { class: "row-main" },
      h("div", { class: "row-title" }, modeChip(task), h("span", { class: "muted small", text: "来自" }),
        endpointChip(sender.endpoint), h("strong", { text: sessionName(sender) }),
        h("code", { class: "field-name", text: task.request_key })),
      h("div", { class: "row-sub" }, "请求 ", idTag(task.request_id), replyProgress(task),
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
      "目录来自已接入的本机会话，可以跨项目或没有项目。"));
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
    h("li", { text: "只有具备启动能力的通道才会尝试打开客户端，可能切换窗口。桌面中继和 Sidecar 需要对应应用保持运行。" }),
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
    select("endpoint", "按端筛选", [["", "全部端"], ...endpointEntries()]),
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
  if (wake.method === null && session.native_route?.reason === "antigravity_sidecar_offline") {
    return "等待接收组件连接";
  }
  if (wake.method === null && session.native_route?.qualification === "verified") {
    return session.native_route.insert ? "请保持客户端运行" : "在线可收件，忙时等待";
  }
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
  ui.route = ROUTES.includes(parts[0]) ? parts[0] : "messaging";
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
  if ((ui.route === "sources" || ui.route === "archive") && state.sources === null) await loadSources();
  if (ui.route === "messaging") await loadMessaging();
  if (ui.route === "service") await loadServiceStatus();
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
  if (token) history.replaceState(null, "", "/#/messaging");
  parseRoute();
  window.addEventListener("hashchange", () => {
    // A link inside the dialog leaves the page it was opened over.
    if (byId("dialog").open) byId("dialog").close();
    parseRoute();
    if (ui.route !== "messaging") cancelMessagingRead();
    if (ui.route !== "service") cancelServiceRead();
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
  await onRoute();
  setInterval(() => {
    if (document.hidden || ui.busy || ui.connection === "expired") return;
    refresh();
    if (ui.route === "messaging") loadMessaging({ quiet: true });
    if (ui.route === "service") loadServiceStatus();
  }, POLL_MS);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && !ui.busy && ui.connection !== "expired") refresh();
  });
}

start();
