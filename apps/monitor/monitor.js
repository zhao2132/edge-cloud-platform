import { EdgeCloudClient } from "/monitor/sdk/index.js";
import { selectCommandPoint, updateCommandReading } from "./command-panel.js";
import { bindLanguage, currentLocale, formatBoolean, formatSourceName, onLanguageChange, t } from "./i18n.js";

const byId = id => document.getElementById(id);
const limit = 100;
const qualityLabels = { NORMAL: ["正常", "Normal"], LOST: ["丢失", "Lost"], ERROR: ["异常", "Error"] };
const qualityLabel = quality => t(...(qualityLabels[quality] || [quality, quality]));
let timeFormat, dateFormat, numberFormat;
function setFormats() {
  const locale = currentLocale();
  timeFormat = new Intl.DateTimeFormat(locale, {hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false});
  dateFormat = new Intl.DateTimeFormat(locale, {month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false});
  numberFormat = new Intl.NumberFormat(locale, {maximumSignificantDigits: 6, useGrouping: false});
}
setFormats();
let client, nodes = [], points = new Map(), readings = new Map(), abortStream, revision = 0, paintId;
let refreshing = false;
let checkingClient;
let alarmWatch;
let watchedTarget;
let shownAlarms;
const option = (text, value = "") => new Option(text, value);
const pointKey = event => event.device_id + "/" + event.point_id;

function localized(item, zh, en) {
  item.dataset.zh = zh;
  item.dataset.en = en;
  item.textContent = t(zh, en);
  return item;
}
function text(id, zh, en) { localized(byId(id), zh, en); }
function localizedOption(zh, en, value = "") {
  return localized(option("", value), zh, en);
}
function badge(id, state, zh, en) {
  const item = byId(id);
  item.dataset.state = state;
  localized(item, zh, en);
}
function message(zh = "", en = "") {
  text("stream-message", zh, en);
  byId("stream-message").hidden = !zh && !en;
}
function cancelWatch() {
  revision++;
  selectCommandPoint(null);
  if (alarmWatch) {
    alarmWatch.controller.abort();
    clearTimeout(alarmWatch.timer);
    alarmWatch = undefined;
  }
  emptyAlarms("idle", "未选测点", "No point selected", "选择测点后查看告警记录。", "Select a point to view alarm history.");
  abortStream?.abort();
  abortStream = undefined;
  readings.clear();
  watchedTarget = undefined;
  badge("live-status", "idle", "未订阅", "Not subscribed");
  message();
  draw();
}
function clearSession(noteZh = "请使用具有测点读取权限的密钥。", noteEn = "Use a key with permission to read points.", state = "idle") {
  client = undefined;
  refreshing = false;
  cancelWatch();
  nodes = [];
  points.clear();
  byId("api-key").value = "";
  byId("api-key").disabled = false;
  byId("connect").hidden = false;
  byId("disconnect").hidden = true;
  byId("refresh").disabled = true;
  byId("node-select").replaceChildren(localizedOption("请先连接", "Connect first"));
  byId("point-select").replaceChildren(localizedOption("等待选择节点", "Select a node first"));
  for (const id of ["node-select", "point-select", "subscribe"]) byId(id).disabled = true;
  text("node-info", "", "");
  byId("manual").hidden = true;
  byId("device-id").value = byId("point-id").value = "";
  text("auth-message", noteZh, noteEn);
  badge("connection-status", state, state === "error" ? "连接失效" : "未连接", state === "error" ? "Connection invalid" : "Disconnected");
}
function failure(error) {
  if (error?.status === 401 || error?.code === "AUTHENTICATION_FAILED") {
    clearSession("密钥无效、已过期或已撤销，请使用有效的访问密钥重新连接。",
      "The key is invalid, expired or revoked. Reconnect with a valid key.", "error");
  } else if (error?.status === 403 || error?.code === "ACCESS_DENIED") {
    clearSession("当前密钥无权访问所选资源。请重新连接并选择已获授权的测点。",
      "This key has no access to the selected resource. Reconnect and select an authorized point.", "error");
  } else {
    return false;
  }
  return true;
}

function emptyAlarms(state, labelZh, labelEn, noteZh, noteEn) {
  shownAlarms = undefined;
  badge("alarm-status", state, labelZh, labelEn);
  text("alarm-rule", "", "");
  byId("alarm-body").replaceChildren();
  byId("alarm-table").hidden = true;
  text("alarm-list-summary", noteZh, noteEn);
}

function alarmReading(row, value, instant, unit) {
  const cell = row.insertCell();
  if (instant == null || value == null) { cell.textContent = "—"; return; }
  cell.append(String(value) + " " + unit);
  const time = document.createElement("time");
  time.dateTime = instant;
  time.title = instant;
  time.textContent = dateFormat.format(Date.parse(instant));
  cell.append(time);
}

function showAlarms(rule, active, resolved) {
  shownAlarms = {rule, active, resolved};
  // A concurrent recovery may appear in both filtered reads. Keep the terminal state.
  const recent = new Set(resolved.map(incident => incident.incident_id));
  const open = active.filter(incident => !recent.has(incident.incident_id));
  if (open.length) badge("alarm-status", "active", "告警中", "Active alarm");
  else if (rule) badge("alarm-status", "clear", "无活动告警", "No active alarm");
  else badge("alarm-status", "unconfigured", "未配置规则", "No rule configured");
  if (rule) text("alarm-rule", `触发 > ${rule.high} ${rule.unit} · 恢复 ≤ ${rule.recovery} ${rule.unit}`,
    `Trigger > ${rule.high} ${rule.unit} · Recovery ≤ ${rule.recovery} ${rule.unit}`);
  else text("alarm-rule", "当前测点没有阈值规则。", "This point has no threshold rule.");
  const table = document.createDocumentFragment();
  for (const incident of [...open, ...resolved]) {
    const row = document.createElement("tr");
    row.dataset.status = incident.status;
    row.insertCell().textContent = incident.status === "ACTIVE" ? t("告警中", "Active") : t("已恢复", "Recovered");
    alarmReading(row, incident.opened_value, incident.opened_at, incident.unit);
    alarmReading(row, incident.resolved_value, incident.resolved_at, incident.unit);
    row.insertCell().textContent = `${incident.high} / ${incident.recovery} ${incident.unit}`;
    table.append(row);
  }
  byId("alarm-table").hidden = !table.childElementCount;
  byId("alarm-body").replaceChildren(table);
  text("alarm-list-summary", `活动 ${open.length} 条 · 最近已恢复 ${resolved.length} 条（最多显示 10 条）`,
    `Active: ${open.length} · Recently recovered: ${resolved.length} (up to 10 shown)`);
}

async function refreshAlarms() {
  const watch = alarmWatch;
  if (!watch || watch.loading || document.hidden) return;
  watch.loading = true;
  clearTimeout(watch.timer);
  const {api, target, controller} = watch;
  const filter = {device_id: target.device_id, point_id: target.point_id};
  try {
    // Fetch the open incident independently of the bounded recovery history.
    const results = await Promise.allSettled([
      api.getAlarmRules(target.node_id, {...filter, limit: 1}, controller.signal),
      api.getAlarms(target.node_id, {...filter, status: "ACTIVE", limit: 1}, controller.signal),
      api.getAlarms(target.node_id, {...filter, status: "RESOLVED", limit: 10}, controller.signal),
    ]);
    if (alarmWatch !== watch) return;
    const rejected = results.filter(result => result.status === "rejected");
    if (rejected.length) {
      throw (rejected.find(result => [401, 403].includes(result.reason?.status)) || rejected[0]).reason;
    }
    const [rules, active, resolved] = results.map(result => result.value);
    showAlarms(rules[0], active, resolved);
  } catch (error) {
    if (alarmWatch === watch && !failure(error)) {
      emptyAlarms("error", "状态未知", "Status unknown", "告警读取失败，稍后自动重试。", "Alarm retrieval failed. Retrying automatically.");
    }
  } finally {
    watch.loading = false;
    if (alarmWatch === watch) watch.timer = setTimeout(refreshAlarms, 3000);
  }
}
function showManual(enabled) {
  byId("manual").hidden = !enabled;
  for (const id of ["device-id", "point-id"]) {
    byId(id).disabled = !enabled;
    byId(id).required = enabled;
  }
}
function eventOrder(a, b) {
  // Cloud record IDs increase monotonically and can exceed Number.MAX_SAFE_INTEGER.
  return a.event_id.length - b.event_id.length ||
    (a.event_id === b.event_id ? 0 : a.event_id > b.event_id ? 1 : -1);
}
function fraction(event) {
  return (/\.(\d+)/.exec(event.observed_at)?.[1] ?? "").padEnd(6, "0").slice(0, 6);
}
function elapsedMicros(a, b) {
  // Subtract milliseconds first. Date.parse alone loses the last three digits.
  return (Date.parse(a.observed_at) - Date.parse(b.observed_at)) * 1000 +
    Number(fraction(a).slice(3)) - Number(fraction(b).slice(3));
}
function observationOrder(a, b) {
  return elapsedMicros(a, b) || eventOrder(a, b);
}
function mergeEvents(events, target) {
  for (const e of events) {
    if (e.node_id === target.node_id && e.point_id === target.point_id && e.device_id === target.device_id) {
      readings.set(e.event_id, e);
    }
  }
  if (readings.size > limit) {
    const oldest = [...readings.values()].sort(observationOrder).slice(0, readings.size - limit);
    for (const e of oldest) readings.delete(e.event_id);
  }
  if (!paintId) paintId = requestAnimationFrame(() => { paintId = undefined; draw(); });
}
const svgNS = "http://www.w3.org/2000/svg";
function svg(tag, attrs, text) {
  const el = document.createElementNS(svgNS, tag);
  for (const [key, value] of Object.entries(attrs)) el.setAttribute(key, value);
  if (text !== undefined) el.textContent = text;
  return el;
}
function readingText(event) {
  return typeof event.value === "boolean" ? formatBoolean(event.value, event.name) : String(event.value);
}
function unitText(event) {
  return event.unit === "rpm" ? t("转/分", "rpm") : event.unit || "";
}
function trend(rows) {
  const plot = byId("trend"), empty = byId("chart-empty");
  const newest = rows.at(-1);
  const digital = typeof newest?.value === "boolean";
  const plottable = e => (digital ? typeof e.value === "boolean" : Number.isFinite(e.value)) &&
    e.quality === "NORMAL" && (e.unit ?? "") === (newest?.unit ?? "");
  const ordered = rows;
  const values = ordered.filter(plottable).map(e => Number(e.value));
  const first = ordered[0];
  const span = newest ? elapsedMicros(newest, first) : 0;
  const ymin = !digital && values.length ? Math.min(...values) : 0;
  const ymax = !digital && values.length ? Math.max(...values) : 1;
  const constant = ymax === ymin;
  // Scale before subtracting to handle the full finite numeric range.
  const scale = Math.max(Math.abs(ymin), Math.abs(ymax)) || 1;
  const low = ymin / scale, high = ymax / scale;
  const left = 94, right = 740, top = 16, bottom = 174;
  const x = e => span === 0 ? (left + right) / 2 : left + elapsedMicros(e, first) / span * (right - left);
  const y = e => constant ? (bottom + top) / 2 : bottom - (e.value / scale - low) / (high - low) * (bottom - top);
  const drawing = document.createDocumentFragment();
  const textAttrs = {fill:"#536c7c", "font-size":"13", "font-family":"system-ui, sans-serif"};
  for (let i = 0; i <= 4; i++) {
    if (digital && i !== 0 && i !== 4) continue;
    const py = top + i * (bottom - top) / 4;
    drawing.append(svg("line", {x1:left, x2:right, y1:py, y2:py, stroke:"#dce6ea", "stroke-dasharray":"4 5"}));
    if (values.length && (!constant || i === 2)) {
      const axisValue = constant ? ymin : ((1 - i / 4) * high + i / 4 * low) * scale;
      const label = digital ? formatBoolean(i === 0, newest.name)
        : Math.abs(axisValue) >= 1e7 || (axisValue !== 0 && Math.abs(axisValue) < 1e-3)
        ? axisValue.toExponential(2) : numberFormat.format(axisValue);
      drawing.append(svg("text", {...textAttrs, x:left-9, y:py+4, "text-anchor":"end"}, label));
    }
  }
  if (values.length) {
    let path = "", gap = true;
    for (const e of ordered) {
      if (!plottable(e)) { gap = true; continue; }
      const px = x(e), py = y(e);
      if (digital && !gap) path += "H" + px.toFixed(2) + "V" + py.toFixed(2) + " ";
      else path += (gap ? "M" : "L") + px.toFixed(2) + " " + py.toFixed(2) + " ";
      drawing.append(svg("circle", {cx:px, cy:py, r:2.4, fill:"#137c83"}));
      gap = false;
    }
    drawing.append(svg("path", {d:path, stroke:"#137c83", fill:"none", "stroke-width":"2.5", "stroke-linejoin":"round"}));
    const formatter = span >= 86_400_000_000 ? dateFormat : timeFormat;
    const ticks = span ? [[left, first, "start"], [right, newest, "end"]] : [[(left + right) / 2, first, "middle"]];
    for (const [px, event, anchor] of ticks) {
      const label = formatter.format(Date.parse(event.observed_at)) + (span && span < 1_000_000 ? "." + fraction(event) : "");
      drawing.append(svg("text", {...textAttrs, x:px, y:200, "text-anchor":anchor}, label));
    }
  }
  empty.hidden = values.length > 0;
  empty.textContent = rows.length ? t("当前记录没有可绘制的有效数据", "No valid readings to plot") : t("等待测点数据", "Waiting for point data");
  plot.replaceChildren(drawing);
}
function draw() {
  const rows = [...readings.values()].sort(observationOrder);
  const last = rows.at(-1);
  if (last) updateCommandReading(watchedTarget, last);
  if (last) byId("point-name").textContent = formatSourceName(last.name) + " · " + pointKey(last);
  else if (watchedTarget) {
    const name = points.get(pointKey(watchedTarget))?.name;
    byId("point-name").textContent = name ? formatSourceName(name) : t("测点 ", "Point ") + pointKey(watchedTarget);
  } else byId("point-name").textContent = t("等待选择数据来源", "Select a data source");
  byId("latest-value").textContent = last ? readingText(last) : "—";
  byId("unit").textContent = last ? unitText(last) : "";
  byId("observed").textContent = last ? timeFormat.format(Date.parse(last.observed_at)) : "—";
  byId("observed").title = last?.observed_at || "";
  byId("quality").textContent = last ? qualityLabel(last.quality) : "—";
  byId("quality").dataset.quality = last?.quality || "";
  byId("count").textContent = t(rows.length + " 条", rows.length + (rows.length === 1 ? " reading" : " readings"));
  byId("records-empty").hidden = rows.length !== 0;
  const table = document.createDocumentFragment();
  for (const e of [...rows].reverse()) {
    const tr = document.createElement("tr");
    for (const value of [dateFormat.format(Date.parse(e.observed_at)), readingText(e) + (e.unit ? " " + unitText(e) : ""), qualityLabel(e.quality), e.event_id]) {
      const td = document.createElement("td");
      td.textContent = value;
      tr.append(td);
    }
    tr.firstChild.title = e.observed_at;
    if (e.quality !== "NORMAL") tr.children[2].className = "bad-quality";
    table.append(tr);
  }
  byId("history-body").replaceChildren(table);
  trend(rows);
}
async function watch() {
  const nodeId = byId("node-select").value;
  if (!client || !nodeId) return;
  cancelWatch();
  const seq = revision, api = client;
  const ids = byId("point-select").value === "manual"
    ? [byId("device-id").value.trim(), byId("point-id").value.trim()]
    : byId("point-select").value.split("/");
  if (ids.length !== 2 || ids.some(id => !/^[0-9]{1,20}$/.test(id) || BigInt(id) > 18446744073709551615n)) {
    message("设备和测点编号必须是 0 至 18446744073709551615 的十进制整数。",
      "Device and point IDs must be decimal integers from 0 to 18446744073709551615.");
    return;
  }
  const [device_id, point_id] = ids.map(id => BigInt(id).toString());
  const target = {node_id:nodeId, device_id, point_id};
  watchedTarget = target;
  selectCommandPoint(api, target, failure, points.get(pointKey(target)));
  alarmWatch = {api, target, controller: new AbortController(), loading: false, timer: undefined};
  emptyAlarms("loading", "正在读取", "Loading", "正在读取所选测点的规则和记录。", "Loading the selected point's rules and alarm history.");
  void refreshAlarms();
  draw();
  badge("live-status", "loading", "正在订阅", "Subscribing");
  const control = new AbortController();
  abortStream = control;
  function ended(error) {
    if (seq !== revision || failure(error)) return;
    revision++;
    control.abort();
    badge("live-status", "gap", "订阅中断", "Subscription interrupted");
    message("实时流已中断，期间可能缺少读数。点击「订阅测点」重新获取最近记录。",
      "The live stream was interrupted and some readings may be missing. Subscribe to the point again to retrieve recent records.");
  }
  try {
    // Subscribe first, then merge the latest history with any events that arrived in flight.
    await api.subscribe([target], event => { if (seq === revision) mergeEvents([event], target); }, ended, control.signal);
    if (seq !== revision) return;
    badge("live-status", "live", "实时订阅中", "Live subscription");
  } catch (error) { ended(error); return; }
  try {
    const history = await api.getTelemetry(nodeId, {device_id, point_id, limit, order_by: "observed_at"});
    if (seq === revision) mergeEvents(history, target);
  } catch (error) {
    if (seq === revision && !failure(error)) message("实时订阅已连接，历史数据读取失败。可点击「订阅测点」重试。",
      "The live stream is connected, but history could not be retrieved. Subscribe to the point again to retry.");
  }
}
function nodeInfo(node) {
  const zh = node ? (node.is_online ? "在线" : "离线") + " · " + node.node_id : "";
  const en = node ? (node.is_online ? "Online" : "Offline") + " · " + node.node_id : "";
  text("node-info", zh, en);
}
function sourceOption(name, value, withId = false) {
  return option(formatSourceName(name) + (withId ? " · " + value : ""), value);
}
async function selectNode(previousPoint) {
  cancelWatch();
  const seq = revision, api = client, node = nodes.find(n => n.node_id === byId("node-select").value);
  points = new Map();
  const choice = byId("point-select");
  choice.replaceChildren(localizedOption("正在查找测点…", "Finding points…"));
  choice.disabled = byId("subscribe").disabled = true;
  byId("device-id").value = byId("point-id").value = "";
  showManual(false);
  nodeInfo(node);
  if (!node || !api) { choice.replaceChildren(localizedOption("暂无节点", "No nodes")); return; }
  try {
    const catalog = await api.listPoints(node.node_id);
    if (seq !== revision) return;
    for (const entry of catalog) points.set(pointKey(entry), entry);
  } catch (error) {
    if (seq !== revision || failure(error)) return;
    message("测点列表读取失败，可输入编号直接订阅或刷新节点。",
      "Points could not be retrieved. Enter IDs manually to subscribe or refresh nodes.");
  }
  choice.replaceChildren(...[...points].map(([key, e]) => e.name ? sourceOption(e.name, key, true) : option(key, key)),
    localizedOption("手动输入编号…", "Enter IDs manually…", "manual"));
  if (previousPoint && points.has(previousPoint)) choice.value = previousPoint;
  choice.disabled = byId("subscribe").disabled = false;
  showManual(choice.value === "manual");
  if (choice.value !== "manual") await watch();
  else if (!byId("stream-message").textContent) message("尚未发现测点。可输入设备、测点编号等待首条读数。",
    "No points found. Enter device and point IDs to wait for the first reading.");
}
async function loadNodes(api, refresh = false) {
  if (refreshing || api !== client) return;
  refreshing = true;
  byId("refresh").disabled = true;
  try {
    const result = await api.listNodes();
    if (api !== client) return;
    nodes = result;
    const list = byId("node-select");
    const selected = list.value, previousPoint = byId("point-select").value;
    list.replaceChildren(...(result.length ? result.map(n => sourceOption(n.name, n.node_id))
      : [localizedOption("无授权节点", "No authorized nodes")]));
    list.disabled = !result.length;
    if (result.some(n => n.node_id === selected)) list.value = selected;
    badge("connection-status", "connected", "已连接", "Connected");
    if (result.length) text("auth-message", "当前可访问 " + result.length + " 个节点。",
      "Accessible nodes: " + result.length + ".");
    else text("auth-message", "当前密钥没有可访问的节点。", "This key has no accessible nodes.");
    await selectNode(selected === list.value ? previousPoint : undefined);
  } catch (error) {
    if (api !== client || failure(error)) return;
    if (refresh) clearSession("节点刷新失败，请重新连接。", "Node refresh failed. Reconnect to the cloud.", "error");
    else clearSession("无法连接云平台，请检查网络与服务地址。", "Unable to connect to the cloud. Check the network and service address.", "error");
  } finally {
    if (api === client) { refreshing = false; byId("refresh").disabled = false; }
  }
}
async function verifySession() {
  // An idle view (e.g. no points yet) has no active WebSocket to report revoked keys.
  const api = client;
  if (!api || checkingClient === api || refreshing || document.hidden) return;
  checkingClient = api;
  try {
    const result = await api.listNodes();
    if (api !== client) return;
    const selected = byId("node-select").value;
    if (selected && !result.some(n => n.node_id === selected)) {
      clearSession("节点授权已变更，请重新连接。", "Node access has changed. Reconnect to the cloud.", "error");
    } else if (selected) {
      const node = result.find(n => n.node_id === selected);
      nodeInfo(node);
    }
  } catch (error) {
    if (api === client && !failure(error)) {
      clearSession("连接状态检查失败，请重新连接。", "Connection status could not be verified. Reconnect to the cloud.", "error");
    }
  } finally {
    if (checkingClient === api) checkingClient = undefined;
  }
}
byId("auth-form").addEventListener("submit", event => {
  event.preventDefault();
  if (client) return;
  try { client = new EdgeCloudClient(location.origin, byId("api-key").value.trim()); }
  catch { clearSession("请输入有效密钥。远程访问需要使用 HTTPS。", "Enter a valid key. Remote access requires HTTPS.", "error"); return; }
  byId("api-key").value = "";
  byId("api-key").disabled = byId("connect").hidden = true;
  byId("disconnect").hidden = false;
  text("auth-message", "正在验证访问权限…", "Verifying access…");
  badge("connection-status", "loading", "正在连接", "Connecting");
  void loadNodes(client);
});
byId("disconnect").addEventListener("click", () => clearSession());
byId("refresh").addEventListener("click", () => { if (client) void loadNodes(client, true); });
byId("node-select").addEventListener("change", () => void selectNode());
byId("point-select").addEventListener("change", () => {
  const manual = byId("point-select").value === "manual";
  showManual(manual);
  if (manual) { cancelWatch(); byId("device-id").focus(); }
  else void watch();
});
byId("source-form").addEventListener("submit", event => { event.preventDefault(); void watch(); });
for (const field of ["device-id", "point-id"]) {
  byId(field).addEventListener("input", () => { if (abortStream) cancelWatch(); });
}
window.addEventListener("pagehide", () => clearSession());
window.setInterval(verifySession, 30000);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) { void verifySession(); void refreshAlarms(); }
});
onLanguageChange(() => {
  setFormats();
  for (const item of byId("node-select").options) {
    const node = nodes.find(n => n.node_id === item.value);
    if (node) item.textContent = formatSourceName(node.name);
  }
  for (const item of byId("point-select").options) {
    const event = points.get(item.value);
    if (event?.name) item.textContent = formatSourceName(event.name) + " · " + item.value;
  }
  if (shownAlarms) showAlarms(shownAlarms.rule, shownAlarms.active, shownAlarms.resolved);
  draw();
});
bindLanguage();
draw();
