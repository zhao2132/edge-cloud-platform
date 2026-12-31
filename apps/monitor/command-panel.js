import { currentLocale, formatBoolean, onLanguageChange, t } from "./i18n.js";

const el = id => document.getElementById(id);
const labels = {
  PENDING: ["等待领取", "Waiting for claim"], CLAIMED: ["边缘已领取", "Claimed at edge"],
  SUCCEEDED: ["读回确认", "Readback confirmed"], FAILED: ["执行失败", "Failed"],
  UNKNOWN: ["结果待确认", "Outcome unknown"], EXPIRED: ["已过期", "Expired"], CANCELLED: ["已取消", "Cancelled"],
};
const resultLabels = {
  READBACK_MATCHED: ["读回值匹配", "Readback matched"],
  TARGET_NOT_ALLOWED: ["目标不允许写入", "Target not allowed"],
  VALUE_NOT_ALLOWED: ["数值不允许写入", "Value not allowed"],
  COMMAND_EXPIRED: ["指令已过期", "Command expired"],
  WRITE_REJECTED: ["写入被拒绝", "Write rejected"],
  WRITE_OUTCOME_UNKNOWN: ["写入结果未知", "Write outcome unknown"],
  READBACK_UNCONFIRMED: ["读回未确认", "Readback unconfirmed"],
  EXECUTION_INTERRUPTED: ["执行中断", "Execution interrupted"],
  KEY_REVOKED: ["密钥已撤销", "Key revoked"],
  KEY_EXPIRED: ["密钥已过期", "Key expired"],
};
const label = (code, dictionary = labels) => dictionary[code] || [code, code];
const receipts = new WeakMap();
let current;
let lastHistory = [];

function text(id, zh, en) {
  const item = el(id);
  item.dataset.zh = zh;
  item.dataset.en = en;
  item.textContent = t(zh, en);
}

function targetKey(t) { return [t.node_id, t.device_id, t.point_id].join("/"); }

function displayValue(value) {
  return typeof value === "boolean" ? formatBoolean(value, current?.name) : JSON.stringify(value);
}

function inputs() {
  const kind = el("command-type").value;
  el("command-value-field").hidden = kind === "boolean";
  el("command-boolean-field").hidden = kind !== "boolean";
  el("command-value").required = kind === "number";
}

function clearValue() {
  el("command-value").value = "";
  el("command-boolean").value = "";
}

function controls(view) {
  const attempt = view?.attempts.get(view.key);
  const writable = Boolean(view?.state?.can_write);
  const blocked = Boolean(view?.state?.blocked_by);
  el("command-form").hidden = !writable;
  for (const id of ["command-value", "command-boolean", "command-type", "send-command"]) {
    el(id).disabled = !writable || blocked || Boolean(attempt);
  }
  el("retry-command").hidden = !writable || blocked || !attempt?.missing || attempt.sending;
  if (attempt) {
    const id = attempt.payload.command_id;
    if (attempt.sending) text("command-receipt", "正在提交 " + id, "Submitting " + id);
    else if (attempt.missing) text("command-receipt", "云端尚未查到 " + id + "。如需重新提交，将沿用原编号和原值。",
      "Command " + id + " is not yet found in the cloud. Retrying will reuse the original ID and value.");
    else text("command-receipt", "正在核对指令 " + id + " 的回执。", "Checking the receipt for command " + id + ".");
  }
}

function showHistory(rows) {
  lastHistory = rows;
  const entries = document.createDocumentFragment();
  for (const command of rows) {
    const row = document.createElement("tr");
    row.dataset.status = command.status;
    const cell = row.insertCell();
    cell.append(new Date(command.created_at).toLocaleString(currentLocale()));
    const id = document.createElement("small");
    id.textContent = command.command_id;
    cell.append(id);
    row.insertCell().textContent = displayValue(command.value);
    row.insertCell().textContent = t(...label(command.status));
    const result = command.result;
    const code = result?.code || command.cancellation_reason;
    if (code) row.dataset.resultCode = code;
    row.insertCell().textContent = [result?.observed_value == null ? "" : displayValue(result.observed_value),
      code ? t(...label(code, resultLabels)) : "", command.released_at ? t("已人工解除暂停", "Manually released") : ""].filter(Boolean).join(" · ") || "—";
    entries.append(row);
  }
  el("command-body").replaceChildren(entries);
  el("command-table").hidden = !rows.length;
}

async function refresh() {
  const view = current;
  if (!view || view.loading || document.hidden || !el("command-panel").open) return;
  clearTimeout(view.timer);
  view.loading = true;
  try {
    const {node_id, device_id, point_id} = view.target;
    const state = await view.api.getCommandState(node_id, device_id, point_id, view.controller.signal);
    if (current !== view) return;
    view.state = state;
    showHistory(state.commands);
    if (state.blocked_by) text("command-access", "测点已暂停，待人工确认指令 " + state.blocked_by,
      "Point paused pending manual review of command " + state.blocked_by);
    else text("command-access",
      (state.can_write ? "已授权写入" : "只读") + (state.commands.length ? " · 最近 " + state.commands.length + " 条指令" : " · 暂无指令"),
      (state.can_write ? "Write access granted" : "Read only") + (state.commands.length
        ? " · " + state.commands.length + (state.commands.length === 1 ? " recent command" : " recent commands") : " · No commands yet"));
    const attempt = view.attempts.get(view.key);
    if (attempt && !attempt.sending) {
      let record = state.commands.find(item => item.command_id === attempt.payload.command_id);
      if (!record) {
        try { record = await view.api.getCommand(node_id, attempt.payload.command_id); }
        catch (error) { if (error.status !== 404) throw error; }
      }
      if (current !== view || view.attempts.get(view.key) !== attempt || attempt.sending) return;
      if (!record) attempt.missing = true;
      else {
        attempt.missing = false;
        if (!["CLAIMED", "PENDING"].includes(record.status)) {
          view.attempts.delete(view.key);
          const [zh, en] = label(record.status);
          text("command-receipt", zh + " · " + record.command_id, en + " · " + record.command_id);
          clearValue();
        }
      }
    }
    controls(view);
  } catch (error) {
    if (current !== view || view.authFailure(error)) return;
    view.state = null;
    text("command-access", "暂时无法核对当前权限和指令状态，正在重新查询。",
      "Unable to verify access and command status. Retrying automatically.");
    controls(view);
  } finally {
    view.loading = false;
    if (current === view && el("command-panel").open && !document.hidden) view.timer = setTimeout(refresh, 2500);
  }
}

export function selectCommandPoint(api, target, authFailure, reading) {
  if (current) {
    clearTimeout(current.timer);
    current.controller.abort();
  }
  current = undefined;
  text("command-access", "", "");
  text("command-receipt", "", "");
  if (target) text("command-target", "节点 / 设备 / 测点 · " + targetKey(target), "Node / Device / Point · " + targetKey(target));
  else text("command-target", "选择测点后查看指令。", "Select a point to view commands.");
  el("command-type").value = typeof reading?.value === "boolean" ? "boolean" : "number";
  clearValue();
  inputs();
  controls();
  showHistory([]);
  if (!api) return;
  if (typeof api.getCommandState !== "function") {
    text("command-access", "请在项目根目录运行 npm --prefix sdk/typescript run build，随后刷新看板以加载新版客户端。",
      "Run npm --prefix sdk/typescript run build from the repository root, then reload the monitor to load the updated SDK.");
    return;
  }
  if (!receipts.has(api)) receipts.set(api, new Map());
  current = {api, target, name: reading?.name, key: targetKey(target), attempts: receipts.get(api), authFailure, controller: new AbortController()};
  void refresh();
}

// Command history works even if the live connection is down. Use the first
// reading only to suggest a type, leaving an in-progress edit untouched.
export function updateCommandReading(target, reading) {
  if (!current || current.target !== target || current.hasReading) return;
  current.hasReading = true;
  current.name = reading.name;
  if (!current.edited && typeof reading.value === "boolean") {
    el("command-type").value = "boolean";
    inputs();
  }
}

el("command-form").addEventListener("input", () => { if (current) current.edited = true; });

function valueFromForm() {
  const kind = el("command-type").value;
  const raw = el("command-value").value;
  if (kind === "text") return raw;
  if (kind === "boolean") {
    if (!el("command-boolean").value) throw Error("BOOLEAN_REQUIRED");
    return el("command-boolean").value === "true";
  }
  const value = Number(raw);
  if (!/^-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?$/.test(raw.trim()) ||
      !Number.isFinite(value) || (Number.isInteger(value) && !Number.isSafeInteger(value))) {
    throw Error("INVALID_NUMBER");
  }
  return value;
}

async function issue(view, attempt) {
  attempt.sending = true;
  attempt.missing = false;
  controls(view);
  try {
    await view.api.createCommand(view.target.node_id, attempt.payload);
  } catch (error) {
    if (error.status >= 400 && error.status < 500 || error.code === "INVALID_ARGUMENT") {
      view.attempts.delete(view.key);
      if (current === view && !view.authFailure(error)) {
        text("command-receipt", "云端未接受这条指令，请核对输入与权限。", "The cloud rejected the command. Check input and permissions.");
      }
    }
    // A lost HTTP reply leaves the original ID in memory. Only reads are retried automatically.
  } finally {
    attempt.sending = false;
    if (current === view) { controls(view); void refresh(); }
  }
}

el("command-form").addEventListener("submit", event => {
  event.preventDefault();
  const view = current;
  if (!view?.state?.can_write || view.state.blocked_by || view.attempts.has(view.key)) return;
  let value;
  try { value = valueFromForm(); }
  catch (error) {
    if (error.message === "BOOLEAN_REQUIRED") text("command-receipt", "请选择开关值。", "Select a boolean value.");
    else text("command-receipt", "请输入有效数值。整数须在浏览器能精确表示的范围内。",
      "Enter a valid number. Integers must be within the browser's exact representable range.");
    return;
  }
  const attempt = {payload: {device_id: view.target.device_id, point_id: view.target.point_id,
    command_id: crypto.randomUUID(), value, ttl_seconds: 60}};
  view.attempts.set(view.key, attempt);
  void issue(view, attempt);
});
el("retry-command").addEventListener("click", () => {
  const view = current, attempt = view?.attempts.get(view.key);
  if (view?.state?.can_write && !view.state.blocked_by && attempt?.missing && !attempt.sending) void issue(view, attempt);
});
el("command-type").addEventListener("change", inputs);
el("command-panel").addEventListener("toggle", () => {
  if (el("command-panel").open) void refresh();
  else if (current) clearTimeout(current.timer);
});
document.addEventListener("visibilitychange", () => { if (!document.hidden) void refresh(); });
onLanguageChange(() => {
  showHistory(lastHistory);
});
