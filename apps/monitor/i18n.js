// All product chrome shares one language preference on this cloud origin.
const STORAGE_KEY = "edge-cloud-language";
const DEFAULT = "zh-CN";
const ENGLISH = "en-US";
const listeners = new Set();
const attributes = ["placeholder", "aria-label", "aria-description", "title", "alt"];

function validLocale(value) {
  return value === ENGLISH || value === DEFAULT ? value : DEFAULT;
}

function storedLocale() {
  try {
    return validLocale(localStorage.getItem(STORAGE_KEY));
  } catch {
    return DEFAULT;
  }
}

let locale = storedLocale();

export function currentLocale() {
  return locale;
}

export function t(zh, en) {
  return locale === ENGLISH ? en : zh;
}

export function onLanguageChange(listener) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

const sourceNames = new Map([
  ["Docker demo · Bicycle gateway", ["容器演示 · 单车网关", "Docker demo · Bicycle gateway"]],
  ["Docker demo · Pump station", ["容器演示 · 泵站", "Docker demo · Pump station"]],
  ["模拟泵站 01 · Pump station", ["模拟泵站 01", "Simulated pump station 01"]],
  ["模拟共享单车站 · Bicycle station", ["模拟共享单车站", "Simulated bicycle station"]],
  ["模拟泵站历史数据 · Maintenance dataset", ["模拟泵站历史数据", "Simulated pump history"]],
  ["BlueBird · 边缘采集站", ["BlueBird 采集站", "BlueBird edge station"]],
  ["Local monitor", ["本地看板", "Local monitor"]],
  ["Temperature", ["温度", "Temperature"]],
  ["Vibration", ["振动", "Vibration"]],
  ["pump_temperature", ["泵站温度", "Pump temperature"]],
  ["pump_vibration", ["泵站振动", "Pump vibration"]],
  ["pump_flow", ["泵站流量", "Pump flow"]],
  ["battery_level", ["电池电量", "Battery level"]],
  ["docked", ["停放状态", "Docked status"]],
  ["ESP32-C3 cooling station", ["ESP32-C3 散热站", "ESP32-C3 cooling station"]],
  ["ESP32 fan operator", ["ESP32 风扇操作员", "ESP32 fan operator"]],
  ["cooling_fan", ["散热风扇开关", "Cooling fan switch"]],
  ["fan_speed", ["风扇转速", "Fan speed"]],
]);

export function formatSourceName(name) {
  // Translate built-in simulator names; retain arbitrary configured names.
  const labels = sourceNames.get(name);
  return labels ? t(...labels) : name;
}

export function formatBoolean(value, name) {
  if (name === "cooling_fan") return value ? t("开", "On") : t("关", "Off");
  if (name === "docked") return value ? t("已停放", "Docked") : t("骑行中", "In use");
  return value ? t("真", "True") : t("假", "False");
}

function localizedElements(root, selector) {
  const matches = [...root.querySelectorAll(selector)];
  if (root.matches?.(selector)) matches.unshift(root);
  return matches;
}

export function bindLanguage(root = document) {
  document.documentElement.lang = locale;
  for (const element of localizedElements(root, "[data-zh][data-en]")) {
    element.textContent = t(element.dataset.zh, element.dataset.en);
  }
  for (const attribute of attributes) {
    const zh = "data-zh-" + attribute;
    const en = "data-en-" + attribute;
    for (const element of localizedElements(root, "[" + zh + "][" + en + "]")) {
      element.setAttribute(attribute, t(element.getAttribute(zh), element.getAttribute(en)));
    }
  }
  const button = document.getElementById("language-switch");
  if (button) {
    button.textContent = t("English", "中文");
    button.lang = t("en", "zh-CN");
    button.setAttribute("aria-label", button.textContent);
    button.title = t("切换界面语言为英语", "Switch interface language to Chinese");
  }
}

function switchLanguage(next, persist = true) {
  if (locale === next) return;
  locale = next;
  if (persist) {
    try { localStorage.setItem(STORAGE_KEY, locale); }
    catch { /* This page can still switch if browser storage is disabled. */ }
  }
  bindLanguage();
  for (const listener of listeners) listener(locale);
}

// Modules run after the HTML has been parsed, so the button is already present.
document.getElementById("language-switch")?.addEventListener("click", () => {
  switchLanguage(locale === DEFAULT ? ENGLISH : DEFAULT);
});
window.addEventListener("storage", event => {
  if (event.key === STORAGE_KEY) switchLanguage(validLocale(event.newValue), false);
});
