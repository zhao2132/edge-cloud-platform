import { t, onLanguageChange, currentLocale, formatSourceName } from "./i18n.js";

const el = id => document.getElementById(id);
const outcomes = {
  UNKNOWN: ["结果待确认", "Outcome unknown"], SUCCEEDED: ["读回已确认", "Readback confirmed"],
  FAILED: ["执行失败", "Execution failed"]
};
const resultCodes = {
  READBACK_MATCHED: ["读回值一致", "Readback matched"],
  TARGET_NOT_ALLOWED: ["目标测点未获授权", "Target not allowed"],
  VALUE_NOT_ALLOWED: ["写入值不允许", "Value not allowed"],
  COMMAND_EXPIRED: ["指令已过期", "Command expired"],
  WRITE_REJECTED: ["设备拒绝写入", "Write rejected"],
  WRITE_OUTCOME_UNKNOWN: ["写入结果未知", "Write outcome unknown"],
  READBACK_UNCONFIRMED: ["读回值未确认", "Readback unconfirmed"],
  EXECUTION_INTERRUPTED: ["执行中断", "Execution interrupted"]
};

function stamp(value) {
  return value ? new Intl.DateTimeFormat(currentLocale(), {dateStyle: "short", timeStyle: "medium"}).format(new Date(value)) : "—";
}

function detail(cell, text) {
  const line = document.createElement("small");
  line.textContent = text;
  cell.append(line);
}

function actor(item) {
  if (item.release_source === "browser") return item.released_by;
  return item.release_source === "admin_api" ? t("管理员接口凭证", "Administrator API credential")
    : t("历史记录未留存处理人", "Reviewer unavailable in historical record");
}

export function installCommandReview(request, onUnauthorized) {
  let scope;
  let timer;
  let feedbackMessage = ["", ""];
  let statusMessage = ["", ""];

  function feedback(zh = "", en = "", outcome = "") {
    feedbackMessage = [zh, en];
    el("unknown-feedback").textContent = t(zh, en);
    el("unknown-feedback").dataset.outcome = outcome;
  }

  function status(zh = "", en = "") {
    statusMessage = [zh, en];
    el("unknown-status").textContent = t(zh, en);
  }

  function showSelected(item) {
    if (!item) return;
    el("unknown-selected").textContent = t("设备 / 测点 ", "Device / Point ") + item.collector_id + "/" + item.tag_id +
      t(" · 写入值 ", " · Value ") + JSON.stringify(item.value) + t(" · 指令 ", " · Command ") + item.command_id;
  }

  function closeForm() {
    if (scope) scope.selected = null;
    el("unknown-form").hidden = true;
    el("unknown-form").reset();
    el("unknown-selected").textContent = "";
  }

  function controls() {
    const busy = Boolean(scope?.posting);
    el("unknown-refresh").disabled = !scope || scope.loading || busy;
    el("unknown-view").disabled = !scope || busy;
    el("unknown-more").disabled = !scope || scope.loading || busy;
    for (const id of ["unknown-cancel", "unknown-note", "unknown-confirm"]) el(id).disabled = busy;
    el("unknown-release").disabled = !scope?.selected || scope.loading || busy ||
      !el("unknown-confirm").checked || !el("unknown-note").value.trim();
    for (const btn of el("unknown-body").querySelectorAll("button")) btn.disabled = busy || scope.loading;
  }

  function selectItem(item) {
    if (!scope || scope.posting || scope.loading || scope.view !== "pending") return;
    if (scope.selected?.command_id === item.command_id) { el("unknown-note").focus(); return; }
    clearTimeout(timer);
    closeForm();
    scope.selected = item;
    feedback();
    showSelected(item);
    el("unknown-form").hidden = false;
    controls();
    el("unknown-note").focus();
  }

  function render(s, updateStatus = true) {
    const rows = document.createDocumentFragment();
    for (const item of s.items) {
      const row = document.createElement("tr");
      row.dataset.commandId = item.command_id;
      row.insertCell().textContent = item.collector_id + "/" + item.tag_id;
      const command = row.insertCell();
      command.textContent = JSON.stringify(item.value);
      detail(command, item.command_id);
      const result = row.insertCell();
      result.textContent = stamp(item.claimed_at);
      detail(result, outcomes[item.status] ? t(...outcomes[item.status]) : item.status);
      if (item.result?.code) {
        detail(result, resultCodes[item.result.code] ? t(...resultCodes[item.result.code]) : item.result.code);
      } else if (item.result_due_at) detail(result, t("回执期限 ", "Result due ") + stamp(item.result_due_at));
      const action = row.insertCell();
      if (s.view === "released") {
        action.textContent = actor(item) + " · " + stamp(item.released_at);
        detail(action, item.release_note);
      } else {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "secondary";
        button.dataset.action = "review";
        button.textContent = t("复核", "Review");
        button.setAttribute("aria-label", t("复核指令 ", "Review command ") + item.command_id);
        button.addEventListener("click", () => selectItem(item));
        action.append(button);
      }
      rows.append(row);
    }
    el("unknown-body").replaceChildren(rows);
    el("unknown-table").hidden = !s.items.length;
    el("unknown-more").hidden = !s.next;
    el("unknown-action-title").textContent = s.view === "pending" ? t("操作", "Action")
      : t("处理人、解除时间及备注", "Reviewer, release time and note");
    if (updateStatus) {
      const [zh, en] = s.view === "pending" ? ["待确认指令", "pending reviews"] : ["解除记录", "release records"];
      if (s.items.length) status(`已显示 ${s.items.length} 条${zh} · 本地时间`,
        `Showing ${s.items.length} ${en} · Local time`);
      else status(`此节点暂无${zh}。`, `No ${en} for this node.`);
    }
    controls();
  }

  async function load(s, {append = false, auto = false} = {}) {
    if (!s || s !== scope || s.loading || s.posting) return;
    clearTimeout(timer);
    s.loading = true;
    controls();
    const query = new URLSearchParams({view: s.view, limit: "25"});
    if (append && s.next) query.set("after", s.next);
    if (!auto) status("正在读取…", "Loading…");
    try {
      const page = await request(s.path + "/unknown-commands?" + query);
      if (scope !== s || s.posting) return;
      if (append) s.paged = true;
      else s.paged = false;
      const items = append ? [...s.items, ...page.items] : page.items;
      if (!auto || s.readFailed || s.next !== page.next_cursor || JSON.stringify(s.items) !== JSON.stringify(items)) {
        s.next = page.next_cursor;
        s.items = [...new Map(items.map(item => [item.command_id, item])).values()];
        if (s.selected && !s.items.some(item => item.command_id === s.selected.command_id)) {
          closeForm();
          feedback("该指令已不在待确认列表。请查看处理记录或设备回执。",
            "The command is no longer awaiting review. Check the release record or device result.");
        }
        render(s);
      }
      s.readFailed = false;
    } catch (error) {
      if (scope !== s) return;
      if (error.status === 401) { onUnauthorized(); return; }
      s.readFailed = true;
      if (!append || error.status === 403 || error.status === 404) {
        closeForm();
        s.items = [];
        s.next = null;
        render(s);
      }
      if (error.status === 403) status("无权查看指令复核记录。", "You do not have permission to view command reviews.");
      else status("读取失败，请刷新重试。", "Could not load command reviews. Refresh and try again.");
    } finally {
      if (scope === s) {
        s.loading = false;
        controls();
        schedule(s);
      }
    }
  }

  function schedule(s) {
    clearTimeout(timer);
    if (s.view === "pending" && !s.paged && !s.posting && !s.selected && !document.hidden) {
      timer = setTimeout(() => void load(s, {auto: true}), 10000);
    }
  }

  function selectNode(session, nodeId = "", name = "", view = "pending") {
    clearTimeout(timer);
    scope = undefined;
    closeForm();
    feedback();
    el("unknown-view").value = view;
    el("unknown-body").replaceChildren();
    el("unknown-node").textContent = "";
    status();
    el("unknown-table").hidden = el("unknown-more").hidden = true;
    const visible = session?.role === "admin" && Boolean(nodeId);
    el("unknown-shortcut").hidden = el("unknown-panel").hidden = !visible;
    if (!visible) return;
    scope = {session, nodeId, name, view, path: "/nodes/" + encodeURIComponent(nodeId), items: [], next: null};
    el("unknown-node").textContent = formatSourceName(name) + " · " + nodeId;
    void load(scope);
  }

  el("unknown-view").addEventListener("change", () => {
    if (scope) selectNode(scope.session, scope.nodeId, scope.name, el("unknown-view").value);
  });
  el("unknown-refresh").addEventListener("click", () => void load(scope));
  el("unknown-more").addEventListener("click", () => void load(scope, {append: true}));
  el("unknown-cancel").addEventListener("click", () => {
    closeForm();
    controls();
    if (scope) schedule(scope);
  });
  el("unknown-note").addEventListener("input", controls);
  el("unknown-confirm").addEventListener("change", controls);
  el("unknown-form").addEventListener("submit", async event => {
    event.preventDefault();
    const s = scope, item = s?.selected, note = el("unknown-note").value.trim();
    if (!item || s.posting || s.loading || !el("unknown-confirm").checked || !note) return;
    s.posting = true;
    clearTimeout(timer);
    controls();
    feedback("正在提交解除记录…", "Submitting the release record…");
    try {
      await request(s.path + "/commands/" + encodeURIComponent(item.command_id) + "/release", {
        method: "POST", body: {confirmed_no_execution_in_progress: true, note},
      });
      if (scope === s) feedback("测点暂停已解除。可在「已解除」查看处理记录。",
        "Point suspension released. View the record under Released.", "ok");
    } catch (error) {
      if (scope !== s) return;
      if (error.status === 401) { onUnauthorized(); return; }
      if (error.status === 409) {
        feedback("指令状态或处理记录已变更，请核对最新列表。",
          "The command status or review record has changed. Check the latest list.", "error");
      } else if (error.status === 422) {
        feedback("请核对处理备注和确认项。", "Check the review note and confirmation.", "error");
      } else {
        feedback("解除结果需核对，请查看待确认列表及解除记录。",
          "The release result could not be verified. Check pending reviews and release records.", "error");
      }
    } finally {
      if (scope === s) {
        s.posting = false;
        closeForm();
        controls();
        void load(s);
      }
    }
  });
  document.addEventListener("visibilitychange", () => {
    clearTimeout(timer);
    if (scope && !document.hidden && !scope.selected && !scope.paged) void load(scope);
  });
  onLanguageChange(() => {
    if (!scope) return;
    el("unknown-node").textContent = formatSourceName(scope.name) + " · " + scope.nodeId;
    render(scope, false);
    showSelected(scope.selected);
    el("unknown-feedback").textContent = t(...feedbackMessage);
    el("unknown-status").textContent = t(...statusMessage);
  });
  return {selectNode};
}
