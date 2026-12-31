"use strict";

const $ = selector => document.querySelector(selector);
const key = "edge-cloud-maintenance-language";
const labels = {
  brand: ["边缘云平台", "Edge Cloud Platform"], back: ["← 维护分析", "← Maintenance"],
  title: ["异常检测对比", "Anomaly detection comparison"], download: ["下载结果文件 ↓", "Download results ↓"],
  loading: ["正在读取实验结果…", "Loading results…"], error: ["无法读取实验结果。", "Unable to load results."],
  cases: ["运行工况", "Operating conditions"], normal: ["正常运行", "Normal"],
  gradual: ["逐渐恶化", "Gradual degradation"], sudden: ["突发异常", "Sudden faults"],
  outage: ["通信中断", "Communication loss"], temperature: ["温度", "Temperature"],
  vibration: ["振动", "Vibration"], flow: ["流量", "Flow rate"], point: ["显示测点", "Show signal"],
  normalInfo: ["泵站负荷周期变化，叠加随机噪声。所有告警均为误报。", "Periodic demand and sensor noise. Every alert is a false alarm."],
  gradualInfo: ["温度和振动逐渐上升，流量逐渐下降。标注从变化开始的第一分钟算起。", "Temperature and vibration rise as flow falls. Labels start at the first minute of drift."],
  suddenInfo: ["依次注入短时振动、流量骤降和多测点异常。三种方法都使用全部测点。", "A vibration burst, a flow drop and a combined fault. All methods use all three signals."],
  outageInfo: ["一次持续断线和两次短暂缺报。曲线留空表示没有读数。", "One sustained outage and two brief losses. Breaks in the line indicate missing readings."],
  truth: ["预设异常区间", "Injected event"], signal: ["告警时段", "Alarm active"],
  inspect: ["查看时刻", "Inspect minute"], noFrame: ["缺报", "Missing"], clear: ["未告警", "No alert"],
  healthy: ["正常时段", "Outside event"], fixed: ["固定阈值", "Fixed limits"],
  rolling: ["滑动均值", "Moving mean"], isolation: ["孤立森林", "Isolation Forest"],
  gap_1: ["缺报 1 次", "1 miss"], gap_3: ["缺报 3 次", "3 misses"], gap_5: ["缺报 5 次", "5 misses"],
  aggregate: ["合并三种设备工况", "Pool all equipment scenarios"],
  equipment: ["设备异常汇总", "Equipment summary"], metrics: ["检测结果", "Detection results"],
  methodName: ["方法", "Method"], accuracy: ["准确率", "Accuracy"], precision: ["精确率", "Precision"],
  recall: ["召回率", "Recall"], false_positive_rate: ["误报率", "False positive rate"],
  false_starts: ["误报次数", "False starts"], fp: ["误报分钟", "False minutes"], f1: ["F1 分数", "F1 score"],
  detected: ["检出 / 事件数", "Detected / total"], missed: ["漏检事件", "Missed"],
  median_delay: ["延迟中位数", "Median delay"], p90_delay: ["延迟第 90 百分位", "90th percentile"],
  minute: ["分", "min"], method: ["数据与评估方法", "Data and evaluation method"],
  normalNote: ["正常工况没有故障事件。连续误报计为一次，误报分钟统计持续时间。", "There are no faults in this scenario. A run of false alerts counts as one false start but can span several minutes."],
  outageNote: ["仅比较连续缺报阈值。延迟从首次缺报起算，短暂缺报触发的告警计入误报。", "Only consecutive-miss rules are compared here. Delay starts at the first missing reading. Brief losses count as negative cases."],
  equipmentNote: ["准确率、精确率、召回率、误报率和 F1 按分钟统计。每次预设异常只记一次检出，延迟仅统计检出的事件。", "Accuracy, precision, recall, false positive rate and F1 use minute-level decisions. Each event can be detected once. Delays exclude missed events."],
  scoring: ["事件开始后、结束前首次新触发的告警记为检出。提前触发且持续的告警不算新检出。恢复后仍告警的分钟计入误报。缺报不会填零，断线结果独立统计。", "An event is detected by a new alarm starting within its interval. An earlier alarm that stays active does not count. Alarm minutes after recovery are false positives. Missing values are never filled with zeros. Link outages are scored separately."],
  limits: ["数据来自模拟泵站。每个随机种子的四种工况共享健康背景，不能将这里的结果直接推广到真实设备。", "These are synthetic pump runs. The four scenarios share the same healthy background for each seed. Results do not establish performance on physical equipment."],
};
let locale = "zh-CN";
try { if (localStorage.getItem(key) === "en") locale = "en"; } catch { /* storage is optional */ }
const tr = (zh, en) => locale === "en" ? en : zh;
const t = id => tr(...labels[id]);
const write = (id, value) => { $(id).textContent = value; };
const number = value => value.toLocaleString(locale, {maximumFractionDigits: 3});
const cell = (kind, text) => {
  const item = document.createElement(kind);
  item.textContent = text;
  return item;
};
const contains = (intervals, minute) => intervals.some(([a, b]) => a <= minute && minute < b);
let data, plot, failed = false, active = "sudden";
const example = () => data.scenarios[active].example;
const clock = minute => [Math.floor(minute / 60), minute % 60].map(n => String(n).padStart(2, "0")).join(":");

function results() {
  const pooled = active !== "outage" && $("#aggregate").checked;
  const scope = pooled ? "equipment" : active;
  const metrics = pooled ? data.equipment : data.scenarios[active].metrics;
  const normal = scope === "normal";
  const fields = normal ? ["accuracy", "false_positive_rate", "false_starts", "fp"] :
    ["accuracy", "precision", "recall", "f1", "false_positive_rate", "false_starts", "detected", "missed", "median_delay", "p90_delay"];
  $("#aggregate-label").hidden = active === "outage";
  write("#results-title", t(scope) + " · " + t("metrics"));
  const count = number(Object.values(metrics)[0].minutes);
  write("#scope", tr(count + " 个评估分钟", count + " evaluated minutes"));
  const header = document.createElement("tr");
  for (const name of ["methodName", ...fields]) {
    const th = cell("th", t(name));
    th.scope = "col";
    header.append(th);
  }
  $("thead").replaceChildren(header);
  $("tbody").replaceChildren();
  for (const [method, row] of Object.entries(metrics)) {
    const line = document.createElement("tr");
    const name = cell("th", t(method));
    name.scope = "row";
    line.append(name);
    for (const field of fields) {
      const value = row[field];
      let display;
      if (value === null) display = "—";
      else if (field.endsWith("_delay")) display = number(value) + " " + t("minute");
      else if (field === "detected") display = value + " / " + row.events;
      else if (["false_starts", "fp", "missed"].includes(field)) display = number(value);
      else display = (100 * value).toFixed(2) + "%";
      const td = cell("td", display);
      if (field === "f1") td.className = "score";
      line.append(td);
    }
    $("tbody").append(line);
  }
  write("#interpretation", t(normal ? "normalNote" : scope === "outage" ? "outageNote" : "equipmentNote"));
}

function draw() {
  if (!data) return;
  const chart = $("#trace"), ctx = chart.getContext("2d");
  const width = chart.clientWidth, height = chart.clientHeight, ratio = devicePixelRatio || 1;
  if (!width) return;
  chart.width = Math.round(width * ratio);
  chart.height = Math.round(height * ratio);
  ctx.scale(ratio, ratio);
  const current = Number($("#minute").value), point = Number($("#point").value);
  const {readings, intervals, alarms} = example();
  const values = readings.map(frame => frame?.[point] ?? null);
  const received = values.filter(v => v !== null);
  const low = Math.min(...received), high = Math.max(...received);
  const left = width < 600 ? (locale === "en" ? 96 : 67) : 130, span = width - left - 15;
  const x = i => left + span * i / readings.length;
  const y = v => 119 - 100 * (v - low) / (high - low || 1);
  plot = {left, span};
  ctx.font = '12px "Segoe UI", system-ui, sans-serif';
  ctx.textAlign = "right";
  ctx.textBaseline = "middle";
  for (const [a, b] of intervals) {
    ctx.fillStyle = "#fce6bd";
    ctx.fillRect(x(a), 8, x(b) - x(a), 125);
  }
  for (const value of [low, (high + low) / 2, high]) {
    ctx.fillStyle = "#dce5de";
    ctx.fillRect(left, y(value), span, 1);
    ctx.fillStyle = "#596c67";
    ctx.fillText(value.toFixed(2), left - 10, y(value));
  }
  ctx.strokeStyle = "#154f51";
  ctx.lineWidth = 1.6;
  ctx.beginPath();
  let join = false;
  for (const [i, value] of values.entries()) {
    if (value === null) { join = false; continue; }
    if (join) ctx.lineTo(x(i + 0.5), y(value));
    else ctx.moveTo(x(i + 0.5), y(value));
    join = true;
  }
  ctx.stroke();
  const triggered = [];
  for (const [i, [method, periods]] of Object.entries(alarms).entries()) {
    const top = 142 + i * 23;
    ctx.fillStyle = "#213f39";
    ctx.fillText(t(method), left - 10, top + 6, left - 12);
    ctx.fillStyle = "#edf2ef";
    ctx.fillRect(left, top, span, 12);
    ctx.fillStyle = "#247f73";
    for (const [a, b] of periods) ctx.fillRect(x(a), top, Math.max(1, x(b) - x(a)), 12);
    if (contains(periods, current)) triggered.push(t(method));
  }
  ctx.fillStyle = "#536864";
  ctx.textAlign = "center";
  for (let i = 0; i <= readings.length; i += width < 600 ? 120 : 60) {
    ctx.fillText(clock(i), Math.min(width - 19, x(i)), 220);
  }
  ctx.fillStyle = "#b86027";
  ctx.fillRect(x(current + 0.5), 5, 1.5, 199);
  const value = values[current];
  if (value !== null) {
    ctx.beginPath();
    ctx.arc(x(current + 0.5), y(value), 4, 0, 2 * Math.PI);
    ctx.fill();
  }
  write("#clock", clock(current));
  write("#reading", value === null ? t("noFrame") : number(value));
  write("#reading-unit", value === null ? "" : ["°C", "mm/s", "L/min"][point]);
  const status = contains(intervals, current) ? t("truth") : t("healthy");
  const description = status + " · " + (triggered.length ? tr("已触发 ", "Alerts from ") +
    triggered.join(tr("、", ", ")) : t("clear"));
  write("#inspect-result", description);
  chart.setAttribute("aria-label", t(active) + " · " + $("#point").selectedOptions[0].textContent + " · " + description);
  $("#minute").setAttribute("aria-valuetext", clock(current) + " · " + $("#reading").textContent + " " + $("#reading-unit").textContent);
}

function render() {
  document.documentElement.lang = locale;
  document.title = t("title");
  for (const item of document.querySelectorAll("[data-label]")) item.textContent = t(item.dataset.label);
  $("#language").lang = tr("en", "zh-CN");
  write("#language", tr("English", "中文"));
  $("#cases").setAttribute("aria-label", t("cases"));
  $("#back").hidden = location.pathname !== "/comparison";
  write("#message", t(failed ? "error" : "loading"));
  if (!data) return;
  const s = data.settings;
  write("#context", tr("泵站合成数据 · 每种工况 " + s.runs + " 轮 · 每轮 " + s.minutes + " 分钟 · 每分钟采样",
    "Synthetic pump data · " + s.runs + " runs per scenario · " + s.minutes + " minutes per run · 1-minute sampling"));
  write("#traces-title", t(active) + tr(" · 示例种子 ", " · Example seed ") + example().seed);
  write("#case-detail", t(active + "Info"));
  for (const item of document.querySelectorAll("[data-case]")) {
    item.setAttribute("aria-pressed", String(item.dataset.case === active));
  }
  write("#fit", tr("独立的正常数据分别用于训练和校准，各有 " + s.training_minutes + " 分钟。固定阈值检验单次读数，滑动均值使用截至当前的 " + s.window + " 分钟，孤立森林使用 " + s.trees + " 棵树。三种方法均以校准分数的第 " + 100 * s.quantile + " 百分位作为阈值。",
    "Separate healthy runs provide " + s.training_minutes + " minutes each for training and calibration. Fixed limits use individual readings, moving means use the last " + s.window + " minutes and Isolation Forest uses " + s.trees + " trees. All three use the " + 100 * s.quantile + "th percentile of their calibration scores."));
  results();
  draw();
}

$("#language").addEventListener("click", () => {
  locale = tr("en", "zh-CN");
  try { localStorage.setItem(key, locale); } catch { /* storage is optional */ }
  render();
});
function choose(name) {
  active = name;
  $("#aggregate").checked = false;
  $("#minute").max = data.settings.minutes - 1;
  $("#minute").value = example().intervals[0]?.[0] ?? 0;
  render();
}
$("#cases").addEventListener("click", event => {
  const button = event.target.closest("[data-case]");
  if (button) choose(button.dataset.case);
});
$("#aggregate").addEventListener("change", results);
$("#point").addEventListener("change", draw);
$("#minute").addEventListener("input", draw);
$("#trace").addEventListener("pointerdown", event => {
  if (!plot) return;
  const x = event.clientX - event.currentTarget.getBoundingClientRect().left - plot.left;
  $("#minute").value = Math.floor(x / plot.span * data.settings.minutes);
  draw();
});
new ResizeObserver(draw).observe($("#trace"));
render();
async function load() {
  try {
    const response = await fetch("/api/comparison");
    if (!response.ok) throw Error();
    data = await response.json();
    $("#experiment").hidden = false;
    $("#message").hidden = true;
    choose(active);
  } catch {
    data = null;
    failed = true;
    $("#experiment").hidden = true;
    $("#message").hidden = false;
    render();
  }
}
load();
