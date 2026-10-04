"use strict";
let csrf = null;
const byId = (id) => document.getElementById(id);
function message(text, error = false) {
  byId("message").textContent = text;
  byId("message").classList.toggle("error", error);
}
async function api(path, options = {}) {
  const response = await fetch(path, {credentials:"same-origin", ...options});
  const data = await response.json();
  if (!response.ok) {
    const error = new Error(data.code || "service_unavailable");
    error.code = data.code; throw error;
  }
  return data;
}
function element(tag, text, className) {
  const node = document.createElement(tag);
  node.textContent = text;
  if (className) node.className = className;
  return node;
}
function render(items) {
  byId("pending").replaceChildren();
  byId("decided").replaceChildren();
  for (const item of items) {
    const card = element("article", "", "card");
    card.append(element("h3", item.title), element("div", item.detail, "detail"));
    if (item.state === "pending") {
      const actions = element("div", "", "actions");
      for (const [choice, label] of [["confirm","确认"],["dismiss","不采用"]]) {
        const button = element("button", label, choice === "dismiss" ? "secondary" : "");
        button.type = "button";
        button.addEventListener("click", async () => {
          for (const b of actions.querySelectorAll("button")) b.disabled = true;
          try {
            await api("/v1/requests/" + encodeURIComponent(item.request_id) + "/decision", {
              method:"POST", headers:{"Content-Type":"application/json","X-ACH-CSRF":csrf},
              body:JSON.stringify({revision:item.revision, choice})
            });
            message("选择已保存。这不会自动提交原客户端中的消息。");
            await refresh();
          } catch (error) {
            message(error.code === "stale_decision" ? "请求已变化，请刷新后重新查看。" : "保存未完成，请刷新核对当前状态。", true);
            for (const b of actions.querySelectorAll("button")) b.disabled = false;
          }
        });
        actions.append(button);
      }
      card.append(actions);
      byId("pending").append(card);
    } else {
      card.append(element("div", item.choice === "confirm" ? "已确认" : "已记录：不采用", "result"));
      byId("decided").append(card);
    }
    card.append(element("div", "请求 " + item.request_id + " · 版本 " + item.revision, "meta"));
  }
  if (!byId("pending").children.length) byId("pending").append(element("div", "暂无待确认请求", "empty"));
  if (!byId("decided").children.length) byId("decided").append(element("div", "尚无已记录的选择", "empty"));
}
async function refresh() {
  const [status, items] = await Promise.all([api("/v1/status"), api("/v1/requests")]);
  byId("connection").textContent = "本机服务已连接";
  byId("generation").textContent = "状态版本 " + status.generation;
  render(items);
  byId("sync-section").hidden = !status.sync_controls_available;
  if (status.sync_controls_available) renderSync(await api("/v1/sync/requests"));
}
function renderSync(data) {
  const container = byId("sync-pending");
  container.replaceChildren();
  function card(title, detail, path, revision, choices, pair = null) {
    const node = element("article", "", "card");
    node.append(element("h3", title), element("div", detail, "detail"));
    if (pair) {
      const reload = element("button", "重新读取项目归属", "secondary");
      reload.type = "button";
      reload.addEventListener("click", async () => {
        reload.disabled = true;
        try {
          await api("/v1/sync/pairs/" + encodeURIComponent(pair.pair_id) + "/refresh-projects", {
            method:"POST", headers:{"X-ACH-CSRF":csrf}
          });
          await refresh();
        } catch (_) {
          message("项目归属未能更新；请核对来源，不会自动配对。", true);
          reload.disabled = false;
        }
      });
      node.append(reload);
    }
    const actions = element("div", "", "actions");
    for (const [choice, label] of choices) {
      const button = element("button", label, "secondary");
      button.type = "button";
      button.disabled = !!pair && choice !== "reject" && !pair.project_confirmation_available;
      button.addEventListener("click", async () => {
        let directoryAcknowledged = false;
        if (pair && choice !== "reject") {
          if (!pair.project_confirmation_available) return;
          if (pair.warnings.includes("project_directories_differ")) {
            const scope = pair.project_scope;
            if (!window.confirm(`两端同名项目的目录不同：
左侧：${scope.left_directory}
右侧：${scope.right_directory}
仍要按所选范围建立配对吗？`)) return;
            directoryAcknowledged = true;
          }
        }
        for (const b of actions.querySelectorAll("button")) b.disabled = true;
        try {
          await api(path, {method:"POST", headers:{"Content-Type":"application/json", "X-ACH-CSRF":csrf},
            body:JSON.stringify({revision, choice, ...(pair ? {directory_difference_acknowledged:directoryAcknowledged} : {})})});
          message("选择已保存。尚未自动向原生会话发送消息；正文接收另行核对。");
          await refresh();
        } catch (error) {
          const reasons = {
            stale_decision: "范围或状态已变化，请重新提出请求后确认。",
            client_project_unknown: "项目归属未知，请重新读取项目元数据。不会用工作目录或手填值代替。",
            client_project_mismatch: "两端项目归属或项目名称不匹配。",
            client_project_ambiguous: "存在多个同名候选，无法自动选择。",
            client_project_changed: "项目归属已变化，请重新读取并审阅后再确认。",
            project_directory_confirmation: "两端项目目录不同，需要确认提示后再继续。",
            runtime_identity_required: "身份核验缺失或已过期。配对、准备、核对回执需要对应报告；批次中途过期时请重新采集 prepare 并执行 sync，正文不会重建。",
            runtime_identity_unverified: "身份报告未与已绑定日志中的采集记录对上。请确认执行的是配对的 Claude 任务；等待记录落盘或重新发起采集，不要重发正文。",
            runtime_identity_changed: "桌面任务或日志实例已变化，同步已暂停。旧绑定和批次已保留，本阶段不迁移。"
          };
          message(reasons[error.code] || "本次选择未完成，请核对来源、范围和当前状态。", true);
          for (const b of actions.querySelectorAll("button")) b.disabled = !!pair && b.dataset.choice !== "reject" && !pair.project_confirmation_available;
        }
      });
      button.dataset.choice = choice;
      actions.append(button);
    }
    node.append(actions, element("div", "所示状态版本 " + revision, "meta"));
    container.append(node);
  }
  for (const p of data.pairs) {
    const left = p.members.left, right = p.members.right;
    const describe = (side, m) => {
      const project = m.client_project;
      const membership = !project || project.kind === "unknown" ? "未知" :
        project.kind === "projectless" ? "明确未归入项目" : `项目：${project.name}；目录：${project.directory}`;
      return `${side}：${m.identity.endpoint} / ${m.identity.session_id}
项目归属：${membership}
` +
        (project && project.kind === "project" && ["claude-folder/1", "claude-folder/2"].includes(project.evidence) ? "Claude Code 项目名取自所选文件夹名。\n" : "") +
        `已归档普通片段 ${m.baseline_parts}；截点 ${m.baseline_end} 字节；分支 ${m.branch}`;
    };
    card("确认配对：" + p.title,
      `${describe("左侧", left)}\n${describe("右侧", right)}\n` +
      (p.warnings.includes("project_directories_differ") ? "注意：同名项目的目录不同，确认时会提示核对。\n" : "") +
      (p.project_confirmation_available ? "项目归属已自动读取，请确认具体会话与接收范围。\n" : "归属未知或不匹配，不能确认配对。可重新读取项目归属。\n") +
      "补齐模式保留目标已有内容。从此处开始模式会保留旧历史，但不会把它标成对方已收到。",
      "/v1/sync/pairs/" + encodeURIComponent(p.pair_id) + "/decision", p.revision,
      [["full_to_left","左侧为新接续目标"],["full_to_right","右侧为新接续目标"],
       ["from_boundaries","双方从此处开始"],["reject","不配对"]], p);
  }
  for (const d of data.capacity) {
    card("处理接收范围", `目标：${d.target.endpoint} / ${d.target.session_id}\n` +
      `批次：${d.delivery_id}\n正文 ${d.body.size} 字节，${d.chunk_count} 个分块；当前状态 ${d.status}。\n` +
      "无法可靠估计剩余容量。引用方式保留全文入口，正文由目标按需读取；不表示全文已进入当前窗口。结果未知时，重复读取可能产生重复输出。",
      "/v1/sync/deliveries/" + encodeURIComponent(d.delivery_id) + "/decision", d.revision,
      [["references","使用引用，按需读取"],["pause","暂停本批次"]]);
  }
  if (!container.children.length) container.append(element("div", "暂无待确认的同步请求", "empty"));
}
byId("refresh").addEventListener("click", () => refresh().catch(() => {
  message("无法连接或会话已失效，请从本机程序重新打开面板。", true);
}));
(async () => {
  const token = new URLSearchParams(location.hash.slice(1)).get("session");
  history.replaceState(null, "", "/");
  try {
    const session = token ? await api("/v1/session", {method:"POST",
      headers:{"Content-Type":"application/json"}, body:JSON.stringify({token})})
      : await api("/v1/session");
    csrf = session.csrf;
    await refresh();
    message("请查看请求后再作选择。关闭页面会保留未决状态。");
  } catch (_) {
    message("会话已失效或服务不可达，请从本机程序重新打开。", true);
  }
})();
