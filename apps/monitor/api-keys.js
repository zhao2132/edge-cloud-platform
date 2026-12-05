import { t, onLanguageChange, currentLocale, formatSourceName } from "./i18n.js";

const el = id => document.getElementById(id);
const formatDate = value => new Intl.DateTimeFormat(currentLocale(), {dateStyle: "short", timeStyle: "short"}).format(new Date(value));
const roles = {viewer: ["观察者", "Viewer"], operator: ["操作员", "Operator"]};
const states = {active: ["有效", "Active"], expired: ["已到期", "Expired"], revoked: ["已撤销", "Revoked"]};

export function installKeyManager({request, onUnauthorized}) {
  let admin;
  let nodeNames = new Map();
  let scopePoints = [];
  let grants = [];
  let keys = [];
  let creating = false;
  let revealedId = "";
  let scopeVersion = 0;
  let listVersion = 0;
  let expiryTimer;
  const revoking = new Set();
  const statusMessages = new Map();

  function status(id, zh = "", en = "", error = false) {
    statusMessages.set(id, [zh, en]);
    el(id).textContent = t(zh, en);
    el(id).dataset.outcome = error ? "error" : "";
  }

  function controls() {
    el("key-fields").disabled = !admin || creating || Boolean(revealedId);
    el("create-key").disabled = !grants.length;
    el("add-grant").disabled = !el("key-node").value || !el("key-scope").value || grants.length >= 256;
    el("grant-write-field").hidden = el("key-role").value !== "operator";
  }

  function discardSecret() {
    revealedId = "";
    el("key-secret").value = "";
    el("key-reveal").hidden = true;
    controls();
  }

  function failure(error, id, fallbackZh, fallbackEn) {
    if (error.status === 401) onUnauthorized();
    else if (error.status === 403) {
      status(id, "管理员权限或会话已变更，请刷新页面。", "Administrator permissions or the session have changed. Refresh the page.", true);
    } else status(id, fallbackZh, fallbackEn, true);
  }

  function grantLabel(g) {
    const target = g.collector_id == null ? t("全部测点", "All points") : g.collector_id + "/" + g.tag_id;
    const node = formatSourceName(nodeNames.get(g.node_id) || g.node_id);
    return node + " · " + target + " · " + (g.can_write ? t("读写", "Read and write") : t("只读", "Read only"));
  }

  function renderDraft() {
    el("grant-list").replaceChildren(...grants.map((g, i) => {
      const li = document.createElement("li");
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "secondary";
      remove.textContent = t("移除", "Remove");
      remove.setAttribute("aria-label", t("移除授权范围 ", "Remove granted scope ") + grantLabel(g));
      remove.addEventListener("click", () => {
        grants.splice(i, 1);
        renderDraft();
      });
      li.append(grantLabel(g), remove);
      return li;
    }));
    controls();
  }

  function keyState(key) {
    if (key.revoked_at) return "revoked";
    if (key.expires_at && Date.parse(key.expires_at) <= Date.now()) return "expired";
    return "active";
  }

  function subtitle(cell, text) {
    const small = document.createElement("small");
    small.textContent = text;
    cell.append(small);
  }

  function renderKeys() {
    clearTimeout(expiryTimer);
    const rows = document.createDocumentFragment();
    let nextExpiry = Infinity;
    for (const key of keys) {
      const state = keyState(key);
      const row = document.createElement("tr");
      row.dataset.keyId = key.key_id;
      row.dataset.state = state;
      const name = row.insertCell();
      name.textContent = formatSourceName(key.name);
      subtitle(name, roles[key.role] ? t(...roles[key.role]) : key.role);
      subtitle(name, key.key_id);
      const scope = row.insertCell();
      for (const grant of key.grants) {
        const line = document.createElement("span");
        line.className = "scope-line";
        line.textContent = grantLabel(grant);
        scope.append(line);
      }
      const lifetime = row.insertCell();
      lifetime.textContent = t(...states[state]);
      if (key.revoked_at) subtitle(lifetime, t("撤销于 ", "Revoked on ") + formatDate(key.revoked_at));
      else if (key.expires_at) subtitle(lifetime, t("到期时间 ", "Expires on ") + formatDate(key.expires_at));
      else subtitle(lifetime, t("长期有效", "No expiration"));
      const actions = row.insertCell();
      if (state === "active") {
        if (key.expires_at) nextExpiry = Math.min(nextExpiry, Date.parse(key.expires_at));
        const revoke = document.createElement("button");
        revoke.type = "button";
        revoke.className = "secondary";
        revoke.dataset.action = "revoke";
        revoke.disabled = revoking.has(key.key_id);
        revoke.textContent = t("撤销", "Revoke");
        revoke.setAttribute("aria-label", t("撤销密钥 ", "Revoke key ") + formatSourceName(key.name));
        revoke.addEventListener("click", () => void revokeKey(key));
        actions.append(revoke);
      } else if (revealedId === key.key_id) discardSecret();
      rows.append(row);
    }
    el("keys-body").replaceChildren(rows);
    el("keys-table").hidden = !keys.length;
    if (Number.isFinite(nextExpiry)) {
      expiryTimer = setTimeout(renderKeys, Math.min(2147483647, Math.max(0, nextExpiry - Date.now() + 1)));
    }
  }

  async function loadKeys() {
    if (!admin) return;
    const version = ++listVersion;
    status("keys-status", "正在读取密钥列表…", "Loading API keys…");
    try {
      const result = await request("/api-keys");
      if (version !== listVersion) return;
      keys = result.reverse();
      renderKeys();
      if (keys.length) {
        status("keys-status", `共 ${keys.length} 个密钥`, `${keys.length} API key(s)`);
      } else {
        status("keys-status", "暂无接入密钥。", "No API keys yet.");
      }
    } catch (error) {
      if (version !== listVersion) return;
      keys = [];
      renderKeys();
      failure(error, "keys-status", "密钥列表读取失败，请刷新列表。", "Could not load API keys. Refresh the list.");
    }
  }

  async function revokeKey(key) {
    if (!admin || revoking.has(key.key_id)) return;
    if (!window.confirm(t(`撤销「${key.name}」？使用它的系统将失去访问权限，尚未被边缘领取的指令会取消。`,
      `Revoke “${key.name}”? Systems using it will lose access, and commands that the edge has not claimed will be canceled.`))) return;
    const owner = admin;
    revoking.add(key.key_id);
    renderKeys();
    try {
      await request("/api-keys/" + encodeURIComponent(key.key_id) + "/revoke", {method: "POST"});
      if (admin !== owner) return;
      if (revealedId === key.key_id) discardSecret();
      status("key-feedback", `已撤销「${key.name}」。`, `Revoked “${key.name}”.`);
    } catch (error) {
      if (admin === owner) failure(error, "key-feedback", "撤销结果待核实，请检查密钥列表。",
        "The revocation result could not be verified. Check the key list.");
    } finally {
      if (admin === owner) {
        revoking.delete(key.key_id);
        await loadKeys();
      }
    }
  }

  function renderScopeOptions() {
    const node = el("key-node").value;
    const scope = el("key-scope");
    const previous = scope.value;
    scope.replaceChildren(new Option(node ? t("选择授权范围…", "Select scope…") : t("等待选择节点", "Select a node first"), ""));
    scope.disabled = !node;
    if (!node) return;
    scope.add(new Option(t("整个节点（含未来测点）", "Entire node (including future points)"), "*"));
    for (const p of scopePoints) {
      const id = p.device_id + "/" + p.point_id;
      scope.add(new Option(p.name ? formatSourceName(p.name) + " · " + id : id, id));
    }
    if ([...scope.options].some(option => option.value === previous)) scope.value = previous;
  }

  async function loadScope() {
    const version = ++scopeVersion;
    const node = el("key-node").value;
    const scope = el("key-scope");
    scopePoints = [];
    scope.value = "";
    renderScopeOptions();
    el("key-write").checked = false;
    status("scope-status");
    controls();
    if (!admin || !node) return;
    try {
      const points = await request("/nodes/" + encodeURIComponent(node) + "/points");
      if (version !== scopeVersion) return;
      scopePoints = points;
      renderScopeOptions();
      if (!points.length) status("scope-status", "此节点尚无已知测点。", "This node has no known points yet.");
    } catch (error) {
      if (version === scopeVersion) failure(error, "scope-status", "测点读取失败，请刷新节点列表。",
        "Could not load points. Refresh the node list.");
    }
  }

  function renderNodeOptions() {
    const node = el("key-node");
    const previous = node.value;
    node.replaceChildren(...[...nodeNames].map(([id, name]) => new Option(formatSourceName(name) + " · " + id, id)));
    node.disabled = !nodeNames.size;
    if (nodeNames.has(previous)) node.value = previous;
    if (!nodeNames.size) node.add(new Option(t("暂无节点", "No nodes"), ""));
  }

  function setNodes(nodes) {
    if (!admin) return;
    nodeNames = new Map(nodes.map(n => [n.node_id, n.name]));
    renderNodeOptions();
    void loadScope();
    renderDraft();
    renderKeys();
  }

  function setSession(info) {
    admin = info?.role === "admin" ? info : undefined;
    listVersion++;
    scopeVersion++;
    nodeNames.clear();
    scopePoints = [];
    revoking.clear();
    creating = false;
    keys = [];
    grants = [];
    el("key-form").reset();
    el("key-node").replaceChildren();
    el("key-scope").replaceChildren();
    el("key-scope").disabled = el("key-node").disabled = true;
    el("key-creator").open = false;
    discardSecret();
    renderDraft();
    renderKeys();
    for (const id of ["scope-status", "key-feedback", "keys-status"]) status(id);
    el("key-shortcut").hidden = el("keys-panel").hidden = !admin;
    if (admin) void loadKeys();
  }

  el("key-node").addEventListener("change", () => void loadScope());
  el("key-scope").addEventListener("change", controls);
  el("key-role").addEventListener("change", () => {
    if (el("key-role").value === "viewer") {
      el("key-write").checked = false;
      for (const grant of grants) grant.can_write = false;
    }
    renderDraft();
  });
  el("add-grant").addEventListener("click", () => {
    const node = el("key-node").value;
    const scope = el("key-scope").value;
    if (!node || !scope || grants.length >= 256) return;
    const [collector, tag] = scope === "*" ? [] : scope.split("/");
    if (grants.some(g => g.node_id === node && g.collector_id === collector && g.tag_id === tag)) {
      status("scope-status", "已添加相同范围。要更改权限，请先移除该项。",
        "This scope is already included. Remove it first to change its permissions.", true);
      return;
    }
    const write = el("key-role").value === "operator" && el("key-write").checked;
    grants.push({node_id: node, collector_id: collector, tag_id: tag, can_write: write});
    status("scope-status");
    renderDraft();
  });
  el("key-form").addEventListener("submit", async event => {
    event.preventDefault();
    if (!admin || creating || revealedId || !grants.length) return;
    const owner = admin;
    const name = el("key-name").value.trim();
    const expiry = el("key-expires").value;
    if (!name || (expiry && !(Date.parse(expiry) > Date.now()))) {
      status("key-feedback", "请填写名称，并将到期时间设在未来或留空。",
        "Enter a name and choose a future expiration time, or leave it blank.", true);
      return;
    }
    creating = true;
    controls();
    const body = {name, role: el("key-role").value, grants, expires_at: expiry ? new Date(expiry).toISOString() : null};
    status("key-feedback", "正在创建密钥…", "Creating API key…");
    try {
      const created = await request("/api-keys", {method: "POST", body});
      if (admin !== owner) return;
      revealedId = created.key_id;
      el("key-secret").value = created.api_key;
      el("key-reveal").hidden = false;
      el("key-secret").focus();
      el("key-secret").select();
      el("key-name").value = el("key-expires").value = "";
      el("key-role").value = "viewer";
      el("key-write").checked = false;
      el("key-scope").value = "";
      grants = [];
      renderDraft();
      status("key-feedback", `已创建「${created.name}」。`, `Created “${created.name}”.`);
      await loadKeys();
    } catch (error) {
      if (admin === owner) {
        if (error.status === 422 || error.status === 404) {
          failure(error, "key-feedback", "请检查密钥名称、有效期及授权范围。",
            "Check the key name, expiration time, and access scope.");
        } else {
          failure(error, "key-feedback", "创建结果待核实。请刷新列表，若已创建但未取得密钥，请撤销后重新创建。",
            "The creation result could not be verified. Refresh the list. If the key was created but its secret was not received, revoke it and create a new key.");
        }
      }
    } finally {
      if (admin === owner) { creating = false; controls(); }
    }
  });
  el("keys-refresh").addEventListener("click", () => void loadKeys());
  el("discard-secret").addEventListener("click", () => {
    discardSecret();
    el("key-name").focus();
  });
  onLanguageChange(() => {
    if (!admin) return;
    renderNodeOptions();
    renderScopeOptions();
    renderDraft();
    renderKeys();
    for (const [id, message] of statusMessages) el(id).textContent = t(...message);
  });
  return {setSession, setNodes, discardSecret};
}
