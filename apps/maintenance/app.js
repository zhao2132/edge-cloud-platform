"use strict";

const $ = selector => document.querySelector(selector);
const storageKey = "edge-cloud-maintenance-language";
const palette = {
  HEALTHY: "#1d715b", NORMAL: "#1d715b", WATCH: "#a47718", WARNING: "#ba6829",
  HIGH_RISK: "#a73f32", TREND_ALERT: "#a73f32", INSUFFICIENT_DATA: "#687873"
};
let locale = "zh-CN";
try {
  if (localStorage.getItem(storageKey) === "en") locale = "en";
} catch { /* language switching works even when storage is disabled */ }
let report = null;
let selected = 0;
let selectedPoint = null;
let message = "loading";

function t(key, fallback = "other") {
  return (Object.hasOwn(labels, key) ? labels[key] : labels[fallback])[locale === "en" ? 1 : 0];
}

function element(tag, value, className) {
  const node = document.createElement(tag);
  if (value !== undefined) node.textContent = value;
  if (className) node.className = className;
  return node;
}

function text(selector, value) {
  $(selector).textContent = value;
}

function number(value, digits = 2) {
  return Number.isFinite(value) ? value.toLocaleString(locale, {
    maximumFractionDigits: digits, useGrouping: false
  }) : "—";
}

function timestamp(value, timeOnly = false) {
  const date = new Date(value);
  if (!Number.isFinite(date.getTime())) return "—";
  const format = date.toISOString();
  const showSeconds = date.getUTCSeconds() !== 0 || date.getUTCMilliseconds() !== 0 ||
    (report && (report.step_seconds % 60 !== 0 || report.window_seconds % 60 !== 0));
  const end = date.getUTCMilliseconds() ? 23 : showSeconds ? 19 : 16;
  return timeOnly ? format.slice(11, end) : format.slice(0, end).replace("T", " ");
}

function interval(start, before) {
  return `${timestamp(start)} – ${timestamp(before, timestamp(start).slice(0, 10) === timestamp(before).slice(0, 10))} UTC`;
}

function duration(seconds) {
  return seconds % 60 === 0 ? `${seconds / 60} ${t("minutes")}` : `${seconds} ${t("seconds")}`;
}

function getPoint(id) {
  return report.points.find(point => point.point_id === id);
}

function pointName(point) {
  const kind = report.device_id === "101" ?
    {"1001/°C": "temperature", "1002/mm/s": "vibration", "1003/L/min": "flow"}[`${point.point_id}/${point.unit}`] : null;
  return kind ? t(kind) : `${t("point")} ${point.point_id}`;
}

function badge(status) {
  const result = element("span", t(status), "badge");
  result.dataset.state = status;
  return result;
}

function evidenceFor(window) {
  return window.evidence.find(evidence => evidence.point_id === selectedPoint);
}

function translate() {
  document.documentElement.lang = locale;
  document.title = t("title");
  document.querySelectorAll("[data-text]").forEach(node => { node.textContent = t(node.dataset.text); });
  document.querySelectorAll("[data-aria]").forEach(node => { node.setAttribute("aria-label", t(node.dataset.aria)); });
  const toggle = $("#language");
  toggle.textContent = locale === "en" ? "中文" : "English";
  toggle.lang = locale === "en" ? "zh-CN" : "en";
  if (!report) {
    text("#message", t(message));
    return;
  }
  renderReport();
}

function renderReport() {
  text("#context", `${t("device")} ${report.device_id} · ${t("node")} ${report.node_id}`);
  text("#period", interval(report.windows[0].start, report.windows.at(-1).before));
  text("#window-meta", `${report.windows.length} ${t("windows")} · ${duration(report.window_seconds)} · ${t("stride")} ${duration(report.step_seconds)}`);
  const pointList = $("#point");
  pointList.replaceChildren();
  for (const point of report.points) {
    const option = element("option", `${pointName(point)} · ${point.point_id} (${point.unit})`);
    option.value = point.point_id;
    pointList.append(option);
  }
  pointList.value = selectedPoint;
  const transitions = $("#transitions");
  transitions.replaceChildren();
  for (const [index, window] of report.windows.entries()) {
    if (index && window.status === report.windows[index - 1].status) continue;
    const button = element("button", undefined, "transition");
    button.type = "button";
    button.dataset.index = index;
    button.dataset.state = window.status;
    const dot = element("span", undefined, "dot");
    dot.setAttribute("aria-hidden", "true");
    const time = element("time", timestamp(window.before));
    time.dateTime = window.before;
    button.append(dot, element("strong", t(window.status)), time);
    transitions.append(button);
  }
  renderQuality();
  const provenance = $("#provenance");
  provenance.replaceChildren();
  for (const key of ["run_id", "trend_run_id", "cleaning_run_id"]) {
    provenance.append(element("dt", t(key)), element("dd", report[key]));
  }
  selectWindow(selected);
}

function renderQuality() {
  const container = $("#quality");
  const openPoints = new Set(Array.from(container.querySelectorAll("details[open]"), node => node.dataset.point));
  container.replaceChildren();
  if (!report.quality) {
    container.append(element("p", t("noQuality"), "empty"));
    return;
  }
  for (const quality of report.quality) {
    const point = getPoint(quality.point_id);
    const row = element("article", undefined, "quality-point");
    const name = element("h3", pointName(point));
    name.append(element("span", `${point.point_id} · ${point.unit}`, "meta-id"));
    row.append(name);
    for (const [key, label] of [["raw_count", "raw"], ["clean_count", "clean"], ["missing_count", "missing"]]) {
      const metric = element("div", undefined, "metric");
      metric.append(element("span", t(label), "metric-label"), element("span", number(quality[key], 0)));
      row.append(metric);
    }
    const detail = element("div", undefined, "quality-detail");
    const reasons = Object.entries(quality.reason_counts || {});
    detail.append(element("p", reasons.length ?
      reasons.map(([reason, count]) => `${t(reason)} × ${number(count, 0)}`).join(" · ") : t("noIssues")));
    if (quality.gaps.length) {
      const details = element("details");
      details.dataset.point = quality.point_id;
      details.open = openPoints.has(quality.point_id);
      details.append(element("summary", `${t("gaps")} (${number(quality.gap_count, 0)})`));
      const list = element("ul");
      for (const gap of quality.gaps) {
        list.append(element("li", `${interval(gap.start, gap.before)} · ${number(gap.count, 0)} ${t("samples")}`));
      }
      details.append(list);
      if (quality.gap_count > quality.gaps.length) details.append(element("p", t("moreGaps")));
      detail.append(details);
    }
    row.append(detail);
    container.append(row);
  }
}

function renderEvidence(window) {
  const body = $("#evidence tbody");
  body.replaceChildren();
  text("#evidence-time", interval(window.start, window.before));
  for (const evidence of window.evidence) {
    const point = getPoint(evidence.point_id);
    const row = element("tr");
    const name = element("td", pointName(point));
    name.append(element("span", `${point.point_id} · ${point.unit}`, "table-unit"));
    const state = element("td");
    state.append(badge(evidence.status));
    const coverage = element("td", Number.isFinite(evidence.coverage) ? `${number(100 * evidence.coverage, 1)}%` : "—");
    if (Number.isFinite(evidence.observed_count) && Number.isFinite(evidence.expected_count)) {
      coverage.append(element("span", `${evidence.observed_count} / ${evidence.expected_count}`, "table-unit"));
    }
    row.append(name, state, element("td", number(evidence.mean)), element("td", number(evidence.slope_per_hour)),
      element("td", number(evidence.deviation)), coverage, element("td", t(evidence.reason)));
    body.append(row);
  }
}

function selectWindow(index) {
  if (!report) return;
  selected = Math.min(report.windows.length - 1, Math.max(0, index));
  const window = report.windows[selected];
  text("#score", number(window.score, 1));
  $("#status").dataset.state = window.status;
  text("#status", t(window.status));
  text("#reason", t(window.reason));
  text("#time", interval(window.start, window.before));
  $("#window").value = selected;
  $("#window").setAttribute("aria-valuetext", timestamp(window.before) + " UTC");
  $("#prev").disabled = selected === 0;
  $("#next").disabled = selected === report.windows.length - 1;
  let current;
  document.querySelectorAll("#transitions button").forEach(button => {
    button.removeAttribute("aria-current");
    if (Number(button.dataset.index) <= selected) current = button;
  });
  if (current) current.setAttribute("aria-current", "true");
  renderEvidence(window);
  renderSensor();
  renderCharts();
}

function renderSensor() {
  const point = getPoint(selectedPoint);
  text("#sensor-value", number(evidenceFor(report.windows[selected])?.mean));
  text("#sensor-unit", point.unit);
}

// Draw the complete time series in window order. Missing values interrupt the line.
function drawChart(canvas, values, states, fixedRange) {
  const bounds = canvas.getBoundingClientRect();
  if (!bounds.width || !bounds.height) return;
  const width = bounds.width;
  const height = bounds.height;
  const ratio = window.devicePixelRatio || 1;
  canvas.width = Math.round(width * ratio);
  canvas.height = Math.round(height * ratio);
  const ctx = canvas.getContext("2d");
  ctx.scale(ratio, ratio);
  const margin = {left: 44, right: 14, top: 11, bottom: 26};
  const plotWidth = width - margin.left - margin.right;
  const plotHeight = height - margin.top - margin.bottom;
  const bottom = height - margin.bottom;
  const finite = values.filter(Number.isFinite);
  let minimum = finite.length ? Math.min(...finite) : 0;
  let maximum = finite.length ? Math.max(...finite) : 1;
  if (fixedRange) {
    [minimum, maximum] = fixedRange;
  } else {
    const pad = (maximum - minimum) * .1 || Math.max(.05 * Math.abs(maximum), .1);
    minimum -= pad;
    maximum += pad;
  }
  const x = index => margin.left + (values.length === 1 ? .5 : index / (values.length - 1)) * plotWidth;
  const y = value => bottom - (value - minimum) / (maximum - minimum) * plotHeight;
  ctx.fillStyle = "#fff";
  ctx.fillRect(0, 0, width, height);
  ctx.font = '11px "Segoe UI", sans-serif';
  ctx.textBaseline = "middle";
  for (let tick = 0; tick <= 4; tick++) {
    const value = minimum + (maximum - minimum) * tick / 4;
    const pos = y(value);
    ctx.strokeStyle = "#e3ebe5";
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(margin.left, pos);
    ctx.lineTo(width - margin.right, pos);
    ctx.stroke();
    ctx.fillStyle = "#556a65";
    ctx.textAlign = "right";
    ctx.fillText(number(value, 1), margin.left - 6, pos, margin.left - 7);
  }
  // Compact axis labels keep the plot interactive at mobile widths.
  const ticks = Math.min(values.length, width > 600 ? 7 : 4);
  const sameDay = timestamp(report.windows[0].before).slice(0, 10) === timestamp(report.windows.at(-1).before).slice(0, 10);
  for (let tick = 0; tick < ticks; tick++) {
    const index = ticks === 1 ? 0 : Math.round((values.length - 1) * tick / (ticks - 1));
    const pos = x(index);
    ctx.fillStyle = "#556a65";
    ctx.textAlign = tick === 0 ? "left" : tick === ticks - 1 ? "right" : "center";
    const stamp = timestamp(report.windows[index].before, sameDay);
    ctx.fillText(sameDay ? stamp : stamp.slice(5), pos, height - 10);
  }
  ctx.save();
  ctx.beginPath();
  ctx.rect(margin.left - 4, margin.top - 4, plotWidth + 8, plotHeight + 8);
  ctx.clip();
  for (let index = 0; index < values.length; index++) {
    if (!Number.isFinite(values[index])) continue;
    const stroke = palette[states[index]] || "#147d71";
    ctx.strokeStyle = stroke;
    ctx.fillStyle = stroke;
    ctx.lineWidth = 2.1;
    const prior = values[index - 1];
    ctx.beginPath();
    if (Number.isFinite(prior)) {
      ctx.moveTo(x(index - 1), y(prior));
      ctx.lineTo(x(index), y(values[index]));
      ctx.stroke();
    } else {
      ctx.arc(x(index), y(values[index]), 2.4, 0, 2 * Math.PI);
      ctx.fill();
    }
  }
  const selectionX = x(selected);
  ctx.lineWidth = 1.2;
  ctx.strokeStyle = "#486a64";
  ctx.setLineDash([4, 3]);
  ctx.beginPath();
  ctx.moveTo(selectionX, margin.top);
  ctx.lineTo(selectionX, bottom);
  ctx.stroke();
  ctx.setLineDash([]);
  if (Number.isFinite(values[selected])) {
    ctx.beginPath();
    ctx.arc(selectionX, y(values[selected]), 4.2, 0, 2 * Math.PI);
    ctx.fillStyle = palette[states[selected]] || "#147d71";
    ctx.fill();
    ctx.lineWidth = 1.5;
    ctx.strokeStyle = "#fff";
    ctx.stroke();
  }
  ctx.restore();
}

function renderCharts() {
  if (!report) return;
  const windows = report.windows;
  drawChart($("#health-chart"), windows.map(window => window.score), windows.map(window => window.status), [0, 100]);
  const evidence = windows.map(evidenceFor);
  drawChart($("#point-chart"), evidence.map(item => item?.mean), evidence.map(item => item?.status), null);
}

$("#language").addEventListener("click", () => {
  locale = locale === "en" ? "zh-CN" : "en";
  try { localStorage.setItem(storageKey, locale); } catch { /* optional persistence */ }
  translate();
});
$("#window").addEventListener("input", event => selectWindow(Number(event.target.value)));
$("#prev").addEventListener("click", () => selectWindow(selected - 1));
$("#next").addEventListener("click", () => selectWindow(selected + 1));
$("#point").addEventListener("change", event => {
  selectedPoint = event.target.value;
  renderSensor();
  renderCharts();
});
$("#transitions").addEventListener("click", event => {
  const button = event.target.closest("button[data-index]");
  if (button) selectWindow(Number(button.dataset.index));
});
for (const chart of document.querySelectorAll("canvas")) {
  chart.addEventListener("click", event => {
    const bounds = chart.getBoundingClientRect();
    const position = (event.clientX - bounds.left - 44) / (bounds.width - 44 - 14);
    selectWindow(Math.round(position * (report.windows.length - 1)));
  });
}
const resize = new ResizeObserver(renderCharts);
resize.observe($("#health-chart"));
resize.observe($("#point-chart"));

async function init() {
  translate();
  try {
    const response = await fetch("/api/report");
    if (!response.ok) throw new Error("Report unavailable");
    const data = await response.json();
    if (!data.windows.length || !data.points.length) {
      message = "noWindows";
      translate();
      return;
    }
    report = data;
    selected = report.windows.length - 1;
    selectedPoint = report.points[0].point_id;
    $("#window").max = selected;
    $("#message").hidden = true;
    $("#dashboard").hidden = false;
    renderReport();
  } catch {
    report = null;
    message = "error";
    $("#dashboard").hidden = true;
    $("#message").hidden = false;
    translate();
  }
}

init();
