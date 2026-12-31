import { currentLocale, formatSourceName, onLanguageChange, t } from "./i18n.js";

const el = id => document.getElementById("prompt-" + id);
const labels = {
  PENDING: ["等待节点领取", "Queued"],
  CLAIMED: ["等待设备回执", "Awaiting receipt"],
  APPLIED: ["已应用", "Applied"],
  FAILED: ["失败", "Failed"],
  CANCELLED: ["已取消", "Cancelled"],
  HASH_MISMATCH: ["文件校验失败", "Integrity check failed"],
  INVALID_AUDIO: ["音频格式无效", "Invalid audio"],
  STALE_VERSION: ["版本过旧", "Stale version"],
  VERIFIED: ["校验通过", "Verified"],
};

// A short, non-musical test signal. No audio asset or external service is required.
function testTone() {
  const rate = 16000, count = 5600;
  const data = new ArrayBuffer(44 + count * 2);
  const view = new DataView(data);
  function text(at, value) {
    for (let i = 0; i < value.length; i++) view.setUint8(at + i, value.charCodeAt(i));
  }
  text(0, "RIFF");
  view.setUint32(4, data.byteLength - 8, true);
  text(8, "WAVEfmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, rate, true);
  view.setUint32(28, rate * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  text(36, "data");
  view.setUint32(40, count * 2, true);
  for (let i = 0; i < count; i++) {
    const gain = Math.min(i / 100, 1) * Math.exp(-4 * i / count);
    view.setInt16(44 + 2 * i, Math.round(6500 * gain * Math.sin(2 * Math.PI * 880 * i / rate)), true);
  }
  return new Blob([data], { type: "audio/wav" });
}

export function installBikePrompt(request, unauthorized) {
  let generation = 0, poll = 0, timer, node, path, state, file, name, id, feedback, submitted;
  let busy = false, context, source, playing = 0;
  const locked = () => state?.items.some(row => ["PENDING", "CLAIMED"].includes(row.status));

  function controls() {
    el("choose").disabled = el("sample").disabled = busy;
    el("preview").disabled = !file;
    el("send").disabled = busy || !file || !state?.supported || locked();
    el("name").textContent = name ? name() : t("未选择文件", "No file selected");
    el("feedback").textContent = feedback ? t(...feedback) : "";
    for (const button of el("history").querySelectorAll("button")) button.disabled = busy;
  }
  function message(text, error = false) {
    feedback = text;
    el("feedback").dataset.outcome = error ? "error" : "ok";
    controls();
  }
  function stop() {
    playing++;
    source?.stop();
    source = undefined;
  }
  function choose(blob, title) {
    stop();
    submitted = undefined;
    file = blob;
    name = title;
    id = blob ? crypto.randomUUID() : undefined;
    message(undefined);
  }
  function fail(error, version) {
    if (version !== generation) return;
    if (error.status === 401 || error.status === 403) return unauthorized();
    const known = {
      409: ["任务状态已变化，请刷新核对。", "Delivery state changed. Refresh to check."],
      413: ["文件超过 512 KiB。", "File exceeds 512 KiB."],
      422: ["音频无效，请检查格式、采样率和时长。", "Invalid audio. Check the format, sample rate and duration."],
    };
    message(known[error.status] || ["请求未确认，请刷新状态后重试。", "Request unconfirmed. Refresh before retrying."], true);
  }
  async function preview() {
    if (!file) return;
    stop();
    const token = playing;
    try {
      context ??= new AudioContext();
      await context.resume();
      const buffer = await context.decodeAudioData(await file.arrayBuffer());
      if (token !== playing) return;
      source = context.createBufferSource();
      source.buffer = buffer;
      source.connect(context.destination);
      source.start();
    } catch {
      if (token === playing) message(["无法试听该文件。", "Cannot preview this audio."], true);
    }
  }
  async function act(action) {
    if (busy || !node) return;
    const version = generation;
    busy = true;
    controls();
    try {
      const done = await action();
      if (version === generation) done();
    } catch (error) {
      fail(error, version);
    } finally {
      if (version === generation) {
        busy = false;
        controls();
        void refresh();
      }
    }
  }
  function rowButton(cell, title, action) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "secondary";
    button.textContent = title;
    button.onclick = () => void act(action);
    cell.append(button);
  }
  function detail(cell, text) {
    const small = document.createElement("small");
    small.textContent = text;
    cell.append(small);
  }
  function render() {
    if (!state?.supported) return;
    const active = state.installed;
    const sent = state.items.find(item => item.delivery_id === submitted);
    if (sent && ["APPLIED", "FAILED", "CANCELLED"].includes(sent.status)) {
      submitted = undefined;
      if (sent.status === "APPLIED") {
        message(["设备已校验并应用 v" + sent.version + "，下次开锁时播放。",
          "Device verified and installed v" + sent.version + " for the next unlock."]);
      } else if (sent.status === "FAILED") {
        message([labels[sent.code][0] + "，原提示音保持不变。", labels[sent.code][1] + ". Previous sound retained."], true);
      }
    }
    el("target").textContent = formatSourceName(node.name) + " · " + node.node_id;
    el("state").textContent = locked() ? t(...labels[state.items[0].status])
      : active ? t("已安装", "Installed") : t("尚未安装", "Not installed");
    el("state").dataset.state = locked() ? "loading" : active ? "live" : "idle";
    el("version").textContent = active ? "v" + active.version : "—";
    el("plays").textContent = active?.plays ?? "—";
    el("history").replaceChildren();
    for (const item of state.items) {
      const row = el("history").insertRow();
      row.dataset.state = item.status;
      const version = row.insertCell();
      version.textContent = "v" + item.version;
      version.title = "SHA-256 · " + item.sha256;
      detail(version, new Date(item.created_at).toLocaleString(currentLocale()));
      const size = row.insertCell();
      size.textContent = (item.duration_ms / 1000).toFixed(2) + t(" 秒", " s");
      detail(size, (item.size / 1024).toFixed(1) + " KiB");
      const status = row.insertCell();
      status.textContent = t(...labels[item.status]);
      if (item.code) detail(status, t(...labels[item.code]));
      if (item.attempts > 1) detail(status, t("领取次数 ", "Claims ") + item.attempts);
      const cell = row.insertCell();
      const url = path + "/" + item.delivery_id;
      rowButton(cell, t("选用", "Select"), async () => {
        const blob = await request(url + "/preview", {audio: true});
        return () => choose(blob, () => t("来自版本 ", "From version ") + "v" + item.version);
      });
      if (item.status === "PENDING") rowButton(cell, t("取消", "Cancel"), async () => {
        await request(url + "/cancel", {method: "POST"});
        return () => message(["任务已取消。", "Delivery cancelled."]);
      });
    }
    el("table").hidden = !state.items.length;
    el("summary").textContent = state.items.length
      ? t("显示最近 10 个版本。选用历史版本后可试听，重新下发会创建新版本。",
          "Up to 10 recent versions. Select one to preview it. Sending it again creates a new version.")
      : t("下发后，单车会在下一次模拟开锁时使用新提示音。", "After installation, the next simulated unlock uses the new sound.");
    controls();
  }
  async function refresh() {
    const version = generation, serial = ++poll;
    clearTimeout(timer);
    try {
      const result = await request(path);
      if (version !== generation || serial !== poll) return;
      const changed = JSON.stringify(state) !== JSON.stringify(result);
      state = result;
      el("panel").hidden = !state.supported;
      if (changed) render();
    } catch (error) {
      if (serial === poll) fail(error, version);
    } finally {
      if (version === generation && serial === poll) {
        timer = setTimeout(refresh, locked() ? 1200 : state?.supported ? 3000 : 12000);
      }
    }
  }
  el("choose").onclick = () => el("file").click();
  el("file").onchange = event => {
    const selected = event.target.files[0];
    event.target.value = "";
    if (!selected || busy) return;
    choose(undefined);
    if (selected.size > 524288 || !selected.size || !/\.wav$/i.test(selected.name)) {
      message(["请选择不超过 512 KiB 的 WAV 文件。", "Choose a WAV file up to 512 KiB."], true);
    } else choose(selected, () => selected.name);
  };
  el("sample").onclick = () => choose(testTone(), () => t("测试音 · 0.35 秒", "Test tone · 0.35 s"));
  el("preview").onclick = preview;
  el("refresh").onclick = refresh;
  el("form").onsubmit = event => {
    event.preventDefault();
    if (el("send").disabled) return;
    void act(async () => {
      const row = await request(path + "/" + id, {method: "PUT", body: file});
      return () => {
        choose(undefined);
        submitted = row.delivery_id;
        message(["已登记版本 v" + row.version + "，请查看下发状态。", "Version v" + row.version + " recorded. Check its delivery status."]);
      };
    });
  };
  onLanguageChange(render);
  return {select(session, selected) {
    generation++;
    clearTimeout(timer);
    busy = false;
    state = node = undefined;
    el("panel").hidden = true;
    el("history").replaceChildren();
    for (const key of ["target", "version", "plays", "state"]) el(key).textContent = "";
    choose(undefined);
    if (session?.role !== "admin" || !selected) return;
    node = selected;
    path = "/nodes/" + node.node_id + "/files/bike-prompt";
    void refresh();
  }};
}
