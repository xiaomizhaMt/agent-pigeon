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
