import { installKeyManager } from "./api-keys.js";
import { installCommandReview } from "./unknown-commands.js";
import { installBikePrompt } from "./bike-prompt.js";
import { bindLanguage, currentLocale, formatSourceName, onLanguageChange, t } from "./i18n.js";

const el = id => document.getElementById(id);
const label = (zh, en) => () => t(zh, en);
const renderText = value => typeof value === "function" ? value() : value;
const roleNames = {admin: label("管理员", "Administrator"), viewer: label("观察者", "Viewer"), operator: label("操作员", "Operator")};
const messages = new Map();
const optionLabels = new Map();
const expired = label("登录已过期，请重新登录。", "Your session expired. Sign in again.");
const accountChanges = typeof BroadcastChannel === "function" ? new BroadcastChannel("edge-management-account") : null;
let session;
let nodes = [];
let points = [];
let nodeId = "";
let point;
let generation = 0;
let timer;
let storageTimer;
let saving = false;
let lastIncidents;
const keys = installKeyManager({
  request,
  onUnauthorized: () => signedOut(expired, "error"),
});
const review = installCommandReview(request, () => signedOut(expired, "error"));
const promptPanel = installBikePrompt(request, () => signedOut(expired, "error"));

function message(id, text = "", outcome = "") {
  messages.set(id, text);
  el(id).textContent = renderText(text);
  el(id).dataset.outcome = outcome;
}

async function request(path, {method = "GET", body, audio = false} = {}) {
  const binary = body instanceof Blob;
  const headers = {Accept: audio ? "audio/wav" : "application/json"};
  if (body !== undefined) headers["Content-Type"] = binary ? "audio/wav" : "application/json";
  if (method !== "GET" && session) headers["X-CSRF-Token"] = session.csrf_token;
  const response = await fetch("/api/management" + path, {
    method, headers, body: binary ? body : JSON.stringify(body),
    cache: "no-store", credentials: "same-origin", referrerPolicy: "same-origin", redirect: "error",
  });
  if (!response.ok) throw Object.assign(new Error("Request failed"), {status: response.status});
  if (audio) return response.blob();
  return response.status === 204 ? null : response.json();
}

function resetSelection() {
  clearTimeout(timer);
  generation++;
  point = undefined;
  saving = false;
  el("save-rule").disabled = false;
  el("rule-form").reset();
  el("rule-form").hidden = true;
  message("rule-summary", label("选择测点后查看规则。", "Select a point to view its rule."));
  message("point-name");
  message("rule-status");
  resetAlarms(label("未选测点", "No point selected"), label("选择测点后查看告警记录。", "Select a point to view its alarm history."));
  return generation;
}

function resetAlarms(state, text) {
  lastIncidents = undefined;
  message("alarm-state", state);
  el("alarm-state").dataset.state = "idle";
  el("alarm-body").replaceChildren();
  el("alarm-table").hidden = true;
  message("alarm-status", text);
}

function options(id, entries, empty, preferred) {
  const select = el(id);
  const visibleEntries = entries.length ? entries : [[empty, ""]];
  optionLabels.set(id, new Map(visibleEntries.map(([text, value]) => [value, text])));
  select.replaceChildren(...visibleEntries.map(([text, value]) => new Option(renderText(text), value)));
  select.disabled = !entries.length;
  if (preferred && entries.some(([, value]) => value === preferred)) select.value = preferred;
}

function signedOut(text = "", outcome = "") {
  session = undefined;
  clearStorage();
  review.selectNode(undefined);
  promptPanel.select();
  keys.setSession(undefined);
  nodes = [];
  points = [];
  nodeId = "";
  resetSelection();
  options("node-select", [], label("请先登录", "Sign in first"));
  options("point-select", [], label("等待选择节点", "Select a node first"));
  el("workspace").hidden = el("account-bar").hidden = true;
  el("login-panel").hidden = false;
  el("login").disabled = false;
  message("identity");
  message("access-mode");
  message("source-status");
  message("session-status", text, outcome);
  el("password").value = "";
}

function handleFailure(error, version, id, fallback) {
  if (version !== generation) return;
  if (error.status === 401) {
    signedOut(expired, "error");
    return;
  }
  if (error.status === 403 || error.status === 404) {
    resetSelection();
    review.selectNode(undefined);
    promptPanel.select();
    nodeId = "";
    nodes = [];
    points = [];
    options("node-select", [], label("请刷新列表", "Refresh the list"));
    options("point-select", [], label("请刷新列表", "Refresh the list"));
    message("source-status", label("当前账号无法访问所选资源，请刷新授权列表。", "Your account cannot access the selected resource. Refresh the authorized list."), "error");
    return;
  }
  message(id, fallback, "error");
}

async function loadNodes(preferredNode, preferredPoint) {
  const version = resetSelection();
  review.selectNode(undefined);
  promptPanel.select();
  nodes = [];
  points = [];
  nodeId = "";
  options("node-select", [], label("正在加载…", "Loading…"));
  options("point-select", [], label("等待选择节点", "Select a node first"));
  message("source-status");
  try {
    const result = await request("/nodes");
    if (version !== generation) return;
    nodes = result;
    keys.setNodes(nodes);
    options("node-select", nodes.map(n => [() => formatSourceName(n.name) + (n.is_online ? t(" · 在线", " · Online") : t(" · 离线", " · Offline")), n.node_id]), label("无授权节点", "No authorized nodes"), preferredNode);
    if (!nodes.length) {
      message("source-status", label("当前账号没有可查看的节点。", "Your account has no visible nodes."));
      return;
    }
    await loadPoints(el("node-select").value === preferredNode ? preferredPoint : undefined);
  } catch (error) {
    handleFailure(error, version, "source-status", label("节点列表读取失败，请刷新重试。", "Could not load nodes. Refresh to retry."));
  }
}

function pointKey(p) { return p.device_id + "/" + p.point_id; }
function pointLabel(p) { return p.name ? formatSourceName(p.name) + " · " + pointKey(p) : pointKey(p); }
function nodePath() { return "/nodes/" + encodeURIComponent(nodeId); }
function filter() { return new URLSearchParams({device_id: point.device_id, point_id: point.point_id}); }

async function loadPoints(preferredPoint) {
  const version = resetSelection();
  nodeId = el("node-select").value;
  review.selectNode(session, nodeId, nodes.find(node => node.node_id === nodeId)?.name);
  promptPanel.select(session, nodes.find(node => node.node_id === nodeId));
  points = [];
  options("point-select", [], label("正在加载…", "Loading…"));
  message("source-status");
  if (!nodeId) return;
  try {
    const result = await request(nodePath() + "/points");
    if (version !== generation) return;
    points = result;
    options("point-select", points.map(p => [() => pointLabel(p), pointKey(p)]), label("暂无可见测点", "No visible points"), preferredPoint);
    if (points.length) await loadPoint();
    else message("source-status", label("节点下暂无可见测点，设备上报后可刷新列表。", "This node has no visible points. Refresh after the device reports data."));
  } catch (error) {
    handleFailure(error, version, "source-status", label("测点列表读取失败，请刷新重试。", "Could not load points. Refresh to retry."));
  }
}

function showRule(rule) {
  message("rule-summary", rule
    ? () => t("触发", "Trigger") + " > " + rule.high + " " + rule.unit + " · " + t("恢复", "Recovery") + " ≤ " + rule.recovery + " " + rule.unit
    : label("当前测点尚未设置告警规则。", "This point has no configured alarm rule."));
  if (session.role !== "admin") return;
  el("high").value = rule?.high ?? "";
  el("recovery").value = rule?.recovery ?? "";
  el("unit").value = rule?.unit ?? point.unit ?? "";
  el("rule-form").hidden = false;
}

function sample(cell, value, unit, instant) {
  cell.textContent = instant ? value + " " + unit : "—";
  if (!instant) return;
  const time = document.createElement("time");
  time.dateTime = instant;
  time.textContent = new Intl.DateTimeFormat(currentLocale(), {dateStyle: "short", timeStyle: "medium"}).format(new Date(instant));
  cell.append(time);
}

function showAlarms(incidents) {
  lastIncidents = incidents;
  const rows = document.createDocumentFragment();
  for (const incident of incidents) {
    const row = document.createElement("tr");
    row.dataset.status = incident.status;
    row.insertCell().textContent = incident.status === "ACTIVE" ? t("告警中", "Active") : t("已恢复", "Resolved");
    sample(row.insertCell(), incident.opened_value, incident.unit, incident.opened_at);
    sample(row.insertCell(), incident.resolved_value, incident.unit, incident.resolved_at);
    rows.append(row);
  }
  const active = incidents.some(item => item.status === "ACTIVE");
  el("alarm-state").dataset.state = active ? "active" : "clear";
  message("alarm-state", active ? label("告警中", "Active alarm") : label("无活动告警", "No active alarms"));
  el("alarm-table").hidden = !incidents.length;
  el("alarm-body").replaceChildren(rows);
  message("alarm-status", incidents.length
    ? () => t("最近 " + incidents.length + " 条记录 · 本地时间", "Latest " + incidents.length + " records · Local time")
    : label("该测点暂无告警记录。", "This point has no alarm history."));
}

async function pollAlarms(version) {
  if (version !== generation || !point) return;
  const readOnly = session.role !== "admin";
  try {
    const query = filter();
    query.set("limit", "10");
    const [incidents, rules] = await Promise.all([
      request(nodePath() + "/alarms?" + query),
      readOnly ? request(nodePath() + "/alarm-rules?" + query) : null,
    ]);
    if (version !== generation) return;
    showAlarms(incidents);
    if (readOnly) showRule(rules[0]);
  } catch (error) {
    if (version !== generation) return;
    resetAlarms(label("暂不可用", "Unavailable"), "");
    if (readOnly) message("rule-summary", label("规则暂不可用。", "Rule unavailable."));
    handleFailure(error, version, "alarm-status", label("读取失败，正在重试。", "Could not load alarms. Retrying."));
  } finally {
    if (version === generation) timer = setTimeout(() => void pollAlarms(version), 3000);
  }
}

async function loadPoint() {
  const version = resetSelection();
  point = points.find(p => pointKey(p) === el("point-select").value);
  if (!point) return;
  const selected = point;
  message("point-name", () => pointLabel(selected));
  message("rule-summary", label("正在读取规则…", "Loading the rule…"));
  resetAlarms(label("读取中", "Loading"), label("正在读取告警记录…", "Loading alarm history…"));
  void pollAlarms(version);
  if (session.role !== "admin") return;
  try {
    const rules = await request(nodePath() + "/alarm-rules?" + filter());
    if (version === generation) showRule(rules[0]);
  } catch (error) {
    if (version !== generation) return;
    message("rule-summary", label("规则暂不可用。", "Rule unavailable."));
    handleFailure(error, version, "rule-status", label("规则读取失败，请刷新列表重试。", "Could not load the rule. Refresh to retry."));
  }
}

function clearStorage() {
  clearTimeout(storageTimer);
  el("storage-panel").hidden = el("storage-queue").hidden = true;
  for (const id of ["storage-name", "storage-state", "storage-count", "storage-watermark", "storage-message"]) {
    message(id);
  }
  el("storage-progress").value = 0;
}

async function pollStorage(account) {
  if (account !== session || account.role !== "admin") return;
  try {
    const status = await request("/history-storage");
    if (account !== session) return;
    const remote = status.backend === "timescaledb";
    const full = remote && status.pending >= status.capacity;
    el("storage-panel").hidden = false;
    message("storage-name", remote ? "TimescaleDB" : "SQLite");
    el("storage-state").dataset.state = !status.available || full ? "error" : "connected";
    message("storage-state", full ? label("队列已满", "Queue full")
      : status.available ? label("可用", "Available") : label("连接中断", "Disconnected"));
    el("storage-queue").hidden = !remote;
    if (remote) {
      el("storage-progress").max = status.capacity;
      el("storage-progress").value = Math.min(status.pending, status.capacity);
      message("storage-count", () => [status.pending, status.capacity].map(n => n.toLocaleString(currentLocale())).join(" / "));
      message("storage-watermark", status.archived_through === "0" ? label("暂无已归档读数", "No archived readings yet")
        : () => t("已归档至事件 ", "Archived through event ") + status.archived_through);
    }
    message("storage-message", full ? label("新读数暂缓接收，边缘端稍后重试。", "New readings are paused. Gateways will retry.")
      : !status.available ? label("读数保存在本地，连接恢复后自动补传。", "Readings are queued locally until the connection recovers.") : "");
    if (!remote) return;
  } catch (error) {
    if (account !== session) return;
    if (error.status === 401) return signedOut(expired, "error");
    clearStorage();
    if (error.status === 403) return;
    el("storage-panel").hidden = false;
    el("storage-state").dataset.state = "error";
    message("storage-state", label("状态未知", "Status unknown"));
  }
  if (account === session) storageTimer = setTimeout(() => void pollStorage(account), 5000);
}

async function signedIn(info) {
  session = info;
  clearStorage();
  if (info.role === "admin") void pollStorage(info);
  keys.setSession(info);
  message("session-status");
  message("identity", () => info.username + " · " + roleNames[info.role]());
  message("access-mode", info.role === "admin" ? label("可编辑", "Editable") : label("只读", "Read only"));
  el("login-panel").hidden = true;
  el("workspace").hidden = el("account-bar").hidden = false;
  el("logout").disabled = false;
  await loadNodes();
}

el("login-form").addEventListener("submit", async event => {
  event.preventDefault();
  if (el("login").disabled) return;
  el("login").disabled = true;
  const version = ++generation;
  message("session-status", label("正在登录…", "Signing in…"));
  try {
    const info = await request("/login", {method: "POST", body: {username: el("username").value.trim(), password: el("password").value}});
    if (version !== generation) return;
    el("password").value = "";
    accountChanges?.postMessage("changed");
    await signedIn(info);
  } catch (error) {
    if (version !== generation) return;
    const reason = {
      401: label("用户名或密码有误，请重试。", "Invalid username or password. Please try again."),
      403: label("请通过本机地址或 HTTPS 打开管理页后再登录。", "Open the management page via localhost or HTTPS before signing in."),
      429: label("登录尝试过于频繁，请等待一分钟再重试。", "Too many login attempts. Wait one minute and try again."),
    }[error.status] || label("登录失败，请检查连接后重试。", "Sign-in failed. Check your connection and try again.");
    signedOut(reason, "error");
    el("password").focus();
  }
});

el("logout").addEventListener("click", async () => {
  el("logout").disabled = true;
  keys.discardSecret();
  const previous = session;
  try {
    await request("/logout", {method: "POST"});
    accountChanges?.postMessage("changed");
    signedOut(label("已退出登录。", "Signed out."));
  } catch (error) {
    if (session !== previous) return;
    if (error.status === 401) signedOut(label("登录已结束。", "Your session has ended."));
    else {
      el("logout").disabled = false;
      message("session-status", label("退出请求失败，请刷新页面后重试。", "Sign-out failed. Refresh the page and try again."), "error");
    }
  }
});

el("rule-form").addEventListener("submit", async event => {
  event.preventDefault();
  if (saving || session?.role !== "admin" || !point) return;
  const high = el("high").valueAsNumber;
  const recovery = el("recovery").valueAsNumber;
  const unit = el("unit").value.trim();
  if (!Number.isFinite(high) || !Number.isFinite(recovery) || recovery >= high || !unit) {
    message("rule-status", label("请输入单位和两个有效数值，恢复阈值须低于触发阈值。", "Enter a unit and two valid numbers. The recovery threshold must be below the trigger threshold."), "error");
    return;
  }
  const version = generation;
  saving = el("save-rule").disabled = true;
  message("rule-status", label("正在保存…", "Saving…"));
  try {
    const path = nodePath() + "/alarm-rules/" + encodeURIComponent(point.device_id) + "/" + encodeURIComponent(point.point_id);
    const rule = await request(path, {method: "PUT", body: {high, recovery, unit}});
    if (version !== generation) return;
    showRule(rule);
    message("rule-status", label("规则已保存。后续符合条件的读数将按新阈值判断。", "Rule saved. New applicable readings will be evaluated against the updated thresholds."), "ok");
  } catch (error) {
    const fallback = {
      409: label("该测点有活动告警。请等告警恢复后再修改阈值。", "This point has an active alarm. Wait for it to resolve before changing thresholds."),
      422: label("规则参数无效，请检查阈值和单位。", "Invalid rule parameters. Check the thresholds and unit."),
    }[error.status] || label("尚未确认规则已保存，请刷新列表核对。", "Could not confirm the rule was saved. Refresh the list to verify.");
    handleFailure(error, version, "rule-status", fallback);
  } finally {
    if (version === generation) saving = el("save-rule").disabled = false;
  }
});

el("node-select").addEventListener("change", () => void loadPoints());
el("point-select").addEventListener("change", () => void loadPoint());
el("refresh").addEventListener("click", () => void loadNodes(nodeId, point && pointKey(point)));

async function restoreSession() {
  const version = generation;
  try {
    const info = await request("/me");
    if (version === generation && info.csrf_token !== session?.csrf_token) await signedIn(info);
  } catch (error) {
    if (version !== generation) return;
    if (error.status === 401) signedOut(session ? label("登录已结束，请重新登录。", "Your session has ended. Sign in again.") : "");
    else if (!session) signedOut(label("暂时无法检查登录状态，请确认云平台可用后重试。", "Could not check your session. Confirm the cloud platform is available and try again."), "error");
  }
}
accountChanges?.addEventListener("message", () => {
  signedOut();
  void restoreSession();
});
window.addEventListener("pageshow", event => { if (event.persisted) void restoreSession(); });
window.addEventListener("pagehide", () => signedOut());
document.addEventListener("visibilitychange", () => { if (!document.hidden && session) void restoreSession(); });

onLanguageChange(() => {
  for (const [id, text] of messages) el(id).textContent = renderText(text);
  for (const [id, labels] of optionLabels) {
    for (const option of el(id).options) {
      if (labels.has(option.value)) option.textContent = renderText(labels.get(option.value));
    }
  }
  if (lastIncidents) showAlarms(lastIncidents);
});
message("session-status", label("正在检查登录状态…", "Checking your session…"));
message("alarm-state", label("未选测点", "No point selected"));
message("alarm-status", label("选择测点后查看告警记录。", "Select a point to view its alarm history."));
bindLanguage();
await restoreSession();
