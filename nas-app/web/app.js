"use strict";

const state = {
  devices: [],
  deviceId: null,
  snapshot: null,
  overview: null,
  timer: null,
  tab: "overview",
  config: null,
  quickDirty: false,
  repoDirty: false,
  packages: [],
  packageManager: "",
  packageDevices: [],
  packageErrors: [],
  packageArch: "",
  reports: [],
  network: null,
  bridgeDiscovered: null,
};

const $ = (id) => document.getElementById(id);

function escapeHtml(value) {
  if (value === null || value === undefined) return "-";
  return String(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

let alertTimer = null;
function hideAlert() {
  if (alertTimer) {
    clearTimeout(alertTimer);
    alertTimer = null;
  }
  const box = $("alert");
  if (!box) return;
  box.className = "alert hidden";
  box.textContent = "";
}

function showAlert(message, ok = false) {
  const box = $("alert");
  if (!box) return;
  if (alertTimer) {
    clearTimeout(alertTimer);
    alertTimer = null;
  }
  if (!message) {
    box.className = "alert hidden";
    box.textContent = "";
    return;
  }
  box.className = ok ? "alert ok" : "alert";
  box.textContent = message;
  alertTimer = setTimeout(hideAlert, ok ? 5000 : 8000);
}

let appStarted = false;

async function api(path, options = {}) {
  const opts = { credentials: "same-origin", ...options };
  const headers = new Headers(options.headers || {});
  if (!headers.has("Content-Type") && opts.body !== undefined && !(opts.body instanceof FormData)) {
    headers.set("Content-Type", "application/json");
  }
  headers.set("X-Requested-With", "QWRTManager");
  opts.headers = headers;
  const resp = await fetch(path, opts);
  let payload = null;
  try {
    payload = await resp.json();
  } catch {
    throw new Error(`HTTP ${resp.status}：响应不是 JSON`);
  }
  if (resp.status === 401 && !path.startsWith("/api/auth/") && !path.startsWith("/api/plugin/")) {
    lockApp("登录已过期，请重新登录");
    const error = new Error("未登录或登录会话已过期");
    error.code = "unauthorized";
    error.payload = payload;
    throw error;
  }
  if (!resp.ok || payload.ok === false) {
    const error = new Error(payload.error || `HTTP ${resp.status}`);
    error.code = payload.code;
    error.payload = payload;
    throw error;
  }
  return payload;
}

function showAuthError(message) {
  const box = $("authError");
  if (!box) return;
  box.textContent = message || "";
  box.className = message ? "alert" : "alert hidden";
}

function setAuthFormMode(configured, message = "") {
  document.body.classList.add("auth-locked");
  const overlay = $("authOverlay");
  if (overlay) overlay.classList.remove("hidden");
  $("authChecking")?.classList.add("hidden");
  const form = $("authForm");
  if (!form) return;
  form.classList.remove("hidden");
  const setupMode = !configured;
  $("authMode").value = setupMode ? "setup" : "login";
  $("authPasswordLabel").textContent = setupMode ? "设置管理员密码" : "管理员密码";
  $("authConfirmWrap").classList.toggle("hidden", !setupMode);
  $("authConfirmPassword").required = setupMode;
  $("authPassword").autocomplete = setupMode ? "new-password" : "current-password";
  $("authPassword").value = "";
  $("authConfirmPassword").value = "";
  $("authSubtitle").textContent = setupMode ? "首次使用：设置管理员密码" : "请输入管理员密码登录";
  $("authHint").textContent = setupMode
    ? "首次使用请设置管理员密码（至少 8 位）。设置后，所有设备数据、报告和操作接口都需要登录后访问。"
    : "管理端已启用访问控制，登录会话 12 小时内有效。";
  $("authSubmitBtn").textContent = setupMode ? "设置密码并进入" : "登录";
  showAuthError(message);
  $("authPassword").focus();
}

function lockApp(message = "登录已过期，请重新登录") {
  if (state.timer) {
    clearInterval(state.timer);
    state.timer = null;
  }
  appStarted = false;
  setAuthFormMode(true, message);
}

async function loadBrandVersion() {
  const el = $("brandVersion");
  if (!el) return;
  try {
    const resp = await fetch("/api/health", { credentials: "same-origin", cache: "no-store" });
    if (!resp.ok) return;
    const payload = await resp.json();
    const version = String((payload && payload.version) || "").trim().replace(/^v/i, "");
    if (version) el.textContent = `v${version}`;
  } catch { /* 版本号读取失败不影响界面 */ }
}

async function refreshAuthStatus() {
  const status = await api("/api/auth/status");
  if (status.corrupt) {
    throw new Error("认证配置文件损坏，请检查数据目录中的 auth.json");
  }
  if (status.authenticated) {
    document.body.classList.remove("auth-locked");
    $("authOverlay")?.classList.add("hidden");
    startAppData();
    return true;
  }
  setAuthFormMode(!!status.configured, "");
  return false;
}

async function handleAuthSubmit(event) {
  event.preventDefault();
  const mode = $("authMode").value;
  const password = $("authPassword").value;
  const confirm = $("authConfirmPassword").value;
  if (mode === "setup") {
    if (password.length < 8) {
      showAuthError("管理员密码长度至少 8 位");
      return;
    }
    if (password !== confirm) {
      showAuthError("两次输入的密码不一致");
      return;
    }
  }
  const btn = $("authSubmitBtn");
  btn.disabled = true;
  try {
    const payload = await api(mode === "setup" ? "/api/auth/setup" : "/api/auth/login", {
      method: "POST",
      body: JSON.stringify(mode === "setup"
        ? { password, password_confirm: confirm }
        : { password }),
    });
    if (payload.authenticated) {
      $("authPassword").value = "";
      $("authConfirmPassword").value = "";
      showAuthError("");
      document.body.classList.remove("auth-locked");
      $("authOverlay")?.classList.add("hidden");
      startAppData();
    }
  } catch (err) {
    showAuthError(err.message || "登录失败");
    $("authPassword").value = "";
    $("authConfirmPassword").value = "";
    $("authPassword").focus();
  } finally {
    btn.disabled = false;
  }
}

async function logoutAdmin() {
  try {
    await api("/api/auth/logout", { method: "POST", body: "{}" });
  } catch { /* 已退出或会话失效都回到登录页 */ }
  lockApp("已退出登录，请输入管理员密码重新登录");
}

async function startAppData() {
  if (appStarted) return;
  appStarted = true;
  try {
    await loadConfig();
    await loadDevices();
    await loadState();
    const d = currentDevice();
    if (!d.last_ts && d.id) {
      await pollNow(true);
    }
  } catch (err) {
    appStarted = false;
    if (err.code === "unauthorized") {
      lockApp("登录已过期，请重新登录");
    } else {
      showAlert(`初始化失败：${err.message}`);
    }
    return;
  }
  startAutoRefresh();
}

function fmtUptime(sec) {
  if (!Number.isFinite(Number(sec))) return "-";
  const s = Number(sec);
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  return d > 0 ? `${d}天 ${h}时 ${m}分` : `${h}时 ${m}分`;
}

function formatBytes(bytes) {
  if (bytes === null || bytes === undefined || !Number.isFinite(Number(bytes))) return "-";
  let value = Number(bytes);
  const units = ["B", "KB", "MB", "GB", "TB"];
  let idx = 0;
  while (value >= 1024 && idx < units.length - 1) {
    value /= 1024;
    idx += 1;
  }
  const digits = idx === 0 ? 0 : (value >= 100 ? 0 : (value >= 10 ? 1 : 2));
  return `${value.toFixed(digits)} ${units[idx]}`;
}

function formatRate(bps) {
  if (bps === null || bps === undefined || !Number.isFinite(Number(bps))) return "-";
  let value = Math.max(0, Number(bps));
  const units = ["bps", "Kbps", "Mbps", "Gbps"];
  let idx = 0;
  while (value >= 1000 && idx < units.length - 1) {
    value /= 1000;
    idx += 1;
  }
  const digits = idx === 0 ? 0 : (value >= 100 ? 0 : (value >= 10 ? 1 : 2));
  return `${value.toFixed(digits)} ${units[idx]}`;
}

function fmtPct(value) {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return "-";
  return `${Number(value).toFixed(1)}%`;
}

function signalClass(rssi) {
  if (rssi === null || rssi === undefined) return "";
  if (rssi >= -60) return "signal-good";
  if (rssi >= -75) return "signal-mid";
  return "signal-bad";
}

function kv(obj, mapping) {
  return mapping.map(([label, key, render]) => {
    if (typeof key === "function" && render === undefined) {
      render = key;
      key = "";
    }
    if (typeof key !== "string") key = key === null || key === undefined ? "" : String(key);
    const raw = key ? key.split(".").reduce((acc, k) => (acc || {})[k], obj) : undefined;
    const value = render ? render(raw, obj) : escapeHtml(raw);
    return `<div class="k">${escapeHtml(label)}</div><div class="v">${value}</div>`;
  }).join("");
}

function isAllMode() {
  return state.deviceId === "__all__" && state.devices.length > 1;
}

function getCheckedIds(boxId) {
  const box = $(boxId);
  if (!box) return [];
  return Array.from(box.querySelectorAll("input[type=checkbox]:checked")).map((el) => el.value);
}

function syncCheckAll(boxId, allId, counterId) {
  const box = $(boxId);
  const all = $(allId);
  if (!box || !all) return;
  const items = Array.from(box.querySelectorAll("input[type=checkbox]"));
  const checked = items.filter((el) => el.checked).length;
  all.checked = items.length > 0 && checked === items.length;
  all.indeterminate = checked > 0 && checked < items.length;
  const counter = counterId ? $(counterId) : null;
  if (counter) counter.textContent = `已选 ${checked} / ${items.length} 台`;
}

function renderDeviceChecklist(boxId, allId, emptyText, counterId) {
  const box = $(boxId);
  if (!box) return;
  const initialized = box.dataset.rendered === "1";
  const prevChecked = new Set(
    Array.from(box.querySelectorAll("input[type=checkbox]:checked")).map((el) => el.value)
  );
  if (!state.devices.length) {
    box.innerHTML = `<div class="empty">${escapeHtml(emptyText)}</div>`;
    box.dataset.rendered = "1";
    syncCheckAll(boxId, allId, counterId);
    return;
  }
  box.innerHTML = state.devices.map((d) => {
    const checked = initialized ? prevChecked.has(d.id) : true;
    const mode = d.last_status === "online" ? "在线" : (d.last_status === "error" ? "采集失败" : "未采集");
    return `<label class="check-item">
      <input type="checkbox" value="${escapeHtml(d.id)}" ${checked ? "checked" : ""}>
      <span><strong>${escapeHtml(d.name || d.id)}</strong>
      <span class="muted"> · ${escapeHtml(d.gateway_ip || d.base_url || "-")} · ${mode} · ${d.has_password ? "连接密钥已配置" : (d.has_token ? "仅 Token 鉴权（未配 SSH 密码）" : "未配置连接密钥")} · ${d.has_token ? "Token 已配置" : "无 Token"}</span></span>
    </label>`;
  }).join("");
  box.dataset.rendered = "1";
  syncCheckAll(boxId, allId, counterId);
}

function renderUpdateDevices() {
  renderDeviceChecklist(
    "updateDevices",
    "updateSelectAll",
    "暂无路由器，请先在上方添加设备或配置接入",
    "updateSelectedCount"
  );
}

function renderAppInstallDevices() {
  renderDeviceChecklist(
    "appInstallDevices",
    "appInstallAll",
    "暂无路由器，请先在“接入”菜单添加设备",
    null
  );
}

function renderTokenDevices() {
  renderDeviceChecklist(
    "tokenDevices",
    "tokenSelectAll",
    "暂无已注册设备，请先在上方添加设备",
    "tokenSelectedCount"
  );
}

function renderWifiBatchDevices() {
  renderDeviceChecklist(
    "wifiBatchDevices",
    "wifiBatchAll",
    "暂无路由器，请先在“接入”菜单添加设备并注册",
    "wifiBatchSelectedCount"
  );
}

function syncWifiBatchSmartMode() {
  const checkbox = $("wifiBatchSmartConnect");
  const on = !!(checkbox && checkbox.checked);
  $("wifiBatchSmartHint")?.classList.toggle("hidden", !on);
  $("wifiBatchUnifiedRow")?.classList.toggle("hidden", !on);
  document.querySelectorAll(".wifi-batch-band-row").forEach((el) => el.classList.toggle("hidden", on));
  if (on) {
    const unifiedSsid = $("wifiBatchUnifiedSsid");
    const unifiedKey = $("wifiBatchUnifiedKey");
    const unifiedEnc = $("wifiBatchUnifiedEnc");
    if (unifiedSsid && !unifiedSsid.value && $("wifiBatch24Ssid")?.value) {
      unifiedSsid.value = $("wifiBatch24Ssid").value;
      if (unifiedKey) unifiedKey.value = $("wifiBatch24Key")?.value || "";
      if (unifiedEnc && $("wifiBatch24Enc")) unifiedEnc.value = $("wifiBatch24Enc").value;
    }
  }
}

function syncWifiSmartForm() {
  const checkbox = $("wifiSmartConnect");
  const on = !!(checkbox && checkbox.checked);
  $("wifiSmartHint")?.classList.toggle("hidden", !on);
  $("wifiBandField")?.classList.toggle("hidden", on);
  $("wifiChannelField")?.classList.toggle("hidden", on);
  if ($("wifiBand")) $("wifiBand").disabled = on;
  if ($("wifiChannel")) $("wifiChannel").disabled = on;
}

function updateWifiBatchVisibility() {
  const panel = $("wifiBatchPanel");
  if (!panel) return;
  const show = isAllMode();
  panel.classList.toggle("hidden", !show);
  $("wifiSinglePanel")?.classList.toggle("hidden", show);
  if (show) {
    renderWifiBatchDevices();
    syncWifiBatchSmartMode();
  }
}

function renderAccessInfo() {
  const allMode = isAllMode();
  const d = currentDevice();
  const status = $("quickStatus");
  const saveBtn = $("quickSaveBtn");
  const deleteBtn = $("deleteDeviceBtn");
  const probeBtn = $("probeBtn");
  const connectBtn = $("connectBtn");
  if (saveBtn) saveBtn.disabled = allMode;
  if (deleteBtn) deleteBtn.disabled = allMode || !d.id;
  [probeBtn, connectBtn].forEach((el) => {
    if (el) el.disabled = allMode;
  });
  if (!status) return;
  if (allMode) {
    status.textContent = "当前为全部设备总览；可直接添加新设备，保存和探测需先在顶部下拉菜单选择具体路由器";
    return;
  }
  if (!d.id) {
    status.textContent = "";
    return;
  }
  const conn = d.last_status === "online" ? "在线" : (d.last_status === "error" ? "采集失败" : "未采集");
  status.textContent = `当前：${d.name || d.id} · ${conn} · 连接密钥：${d.has_password ? "已配置" : (d.has_token ? "未配置（当前仅用 API Token 鉴权）" : "未配置")} · API Token：${d.has_token ? "已配置" : "未配置"} · 地址 ${d.base_url || "-"}`;
}

function populateAccessForm(force = false) {
  const form = $("quickDeviceForm");
  if (!form) return;
  const d = currentDevice();
  if (isAllMode() || !d.id) return;
  const sameDevice = form.dataset.deviceId === d.id;
  if (!force && (state.quickDirty || sameDevice)) return;
  $("quickIp").value = d.gateway_ip || "";
  $("quickKey").value = "";
  form.dataset.deviceId = d.id;
  state.quickDirty = false;
}

async function loadConfig() {
  try {
    const payload = await api("/api/config");
    state.config = payload.config || payload;
    const input = $("updateRepoInput");
    if (input && !state.repoDirty) {
      input.value = state.config.update_repo || "TZYLXS/opmanager";
    }
  } catch (err) {
    showAlert(`读取配置失败：${err.message}`);
  }
}

async function loadDevices() {
  const data = await api("/api/devices");
  state.devices = data.devices || [];
  const select = $("deviceSelect");
  const multi = state.devices.length > 1;
  const ids = new Set(state.devices.map((d) => d.id));
  if (state.deviceId === "__all__" && !multi) state.deviceId = null;
  if (state.deviceId && state.deviceId !== "__all__" && !ids.has(state.deviceId)) state.deviceId = null;
  if (!state.deviceId) {
    state.deviceId = multi ? "__all__" : (state.devices[0] ? state.devices[0].id : null);
  }
  const options = [];
  if (multi) options.push(`<option value="__all__">全部设备（总览）</option>`);
  options.push(...state.devices.map((d) =>
    `<option value="${escapeHtml(d.id)}">${escapeHtml(d.name || d.id)}</option>`
  ));
  select.innerHTML = options.join("");
  if (state.deviceId) select.value = state.deviceId;
  renderDeviceBadge();
  renderAccessInfo();
  populateAccessForm(false);
  renderUpdateDevices();
  renderAppInstallDevices();
  renderTokenDevices();
  renderWifiBatchDevices();
}

function currentDevice() {
  if (isAllMode()) return {};
  return state.devices.find((d) => d.id === state.deviceId) || {};
}

function merlinAdminUrl(dev, fallbackName = "") {
  if (!dev || typeof dev !== "object") return "";
  const kind = [dev.vendor, dev.distro, dev.firmware, dev.name, fallbackName]
    .filter(Boolean).join(" ").toLowerCase();
  if (!/(merlin|asuswrt)/.test(kind)) return "";
  const host = String(dev.lan_ip || "").trim();
  if (!host || !/^[A-Za-z0-9.:-]+$/.test(host)) return "";
  return `http://${host}/`;
}

function updateMerlinEntry() {
  const btn = $("merlinEntryBtn");
  if (!btn) return;
  const d = data();
  const url = d && !isAllMode() ? merlinAdminUrl(d.device, currentDevice().name) : "";
  if (url) {
    btn.href = url;
    btn.title = `打开梅林管理页面：${url}`;
    btn.classList.remove("hidden");
  } else {
    btn.classList.add("hidden");
    btn.removeAttribute("href");
    btn.removeAttribute("title");
  }
}

function renderDeviceBadge() {
  const badge = $("modeBadge");
  const pollBtn = $("pollBtn");
  if (isAllMode()) {
    const ov = state.overview || {};
    const online = Number(ov.online_count || 0);
    const total = Number(ov.devices_total || state.devices.length || 0);
    badge.textContent = `${online} / ${total} 在线`;
    badge.className = online === total && total > 0 ? "badge ok" : (online > 0 ? "badge mock" : "badge err");
    $("lastTs").textContent = ov.ts ? `汇总 ${ov.ts}` : "等待汇总数据";
    if (pollBtn) pollBtn.textContent = "全部巡检";
    return;
  }
  if (pollBtn) pollBtn.textContent = "立即巡检";
  const d = currentDevice();
  if (!d.id) {
    badge.textContent = "无设备";
    badge.className = "badge err";
    $("lastTs").textContent = "尚未采集";
    return;
  }
  if (d.last_status === "error") {
    badge.textContent = "采集失败";
    badge.className = "badge err";
  } else if (d.simulated) {
    badge.textContent = "仿真数据";
    badge.className = "badge mock";
  } else if (d.last_status === "online") {
    badge.textContent = "在线";
    badge.className = "badge ok";
  } else {
    badge.textContent = d.adapter || "未采集";
    badge.className = "badge";
  }
  $("lastTs").textContent = d.last_ts ? `上次采集 ${d.last_ts}` : "尚未采集";
}

async function loadState() {
  if (isAllMode()) {
    try {
      state.overview = await api("/api/overview");
      state.snapshot = null;
      renderAll();
    } catch (err) {
      state.overview = null;
      renderEmpty(err.message);
    }
    return;
  }
  if (!state.deviceId) {
    state.snapshot = null;
    renderEmpty("暂无路由器，请在“接入”菜单添加设备");
    return;
  }
  state.overview = null;
  try {
    const payload = await api(`/api/state?device_id=${encodeURIComponent(state.deviceId)}`);
    state.snapshot = payload;
    renderAll();
  } catch (err) {
    state.snapshot = null;
    renderEmpty(err.message);
  }
}

function data() {
  return state.snapshot && state.snapshot.ok ? state.snapshot.data : null;
}

function renderEmpty(message) {
  const msg = escapeHtml(message || "暂无数据，点击“立即巡检”。");
  updateMerlinEntry();
  const cols = isAllMode() ? 10 : 9;
  $("overviewCards").innerHTML = `<div class="empty">${msg}</div>`;
  $("deviceInfo").innerHTML = `<div class="empty">${msg}</div>`;
  $("systemInfo").innerHTML = "";
  $("portStatus").innerHTML = "";
  $("wanInfo").innerHTML = "";
  $("ppeView").innerHTML = "";
  $("hnatBadge").textContent = "";
  $("hnatBadge").className = "badge";
  $("portsBody").innerHTML = `<tr><td colspan="9" class="empty">${msg}</td></tr>`;
  $("portsCount").textContent = "";
  $("clientsBody").innerHTML = `<tr><td colspan="${cols}" class="empty">${msg}</td></tr>`;
  $("clientsCount").textContent = "";
  $("wifiView").innerHTML = `<div class="empty">${msg}</div>`;
  const meshView = $("meshView");
  if (meshView) meshView.innerHTML = `<div class="empty">${msg}</div>`;
  const meshSummary = $("meshSummary");
  if (meshSummary) meshSummary.innerHTML = "";
  const meshStandard = $("meshStandard");
  if (meshStandard) meshStandard.textContent = "";
  if (isAllMode()) {
    $("aggregatePanel").classList.add("hidden");
    $("detailOverview").classList.add("hidden");
  }
}

function renderAggregate() {
  const ov = state.overview || {};
  $("aggregatePanel").classList.remove("hidden");
  $("detailOverview").classList.add("hidden");
  const ppe = Array.isArray(ov.ppe) ? ov.ppe : [];
  const ppeText = ppe.length ? ppe.map((p) => fmtPct(p.usage_pct)).join(" / ") : "-";
  const ppeHint = ppe.length
    ? ppe.map((p) => `${p.id}: ${p.bound ?? "-"}/${p.total ?? "-"}`).join(" · ")
    : "暂无 PPE 数据";
  const cards = [
    ["路由器在线", `${ov.online_count ?? 0} / ${ov.devices_total ?? 0}`, `采集失败 ${ov.error_count ?? 0} · 未采集 ${ov.never_count ?? 0} · 停用 ${ov.disabled_count ?? 0}`],
    ["平均 CPU 使用率", fmtPct(ov.cpu_usage_pct), "按在线路由器平均值计算"],
    ["内存总使用", fmtPct(ov.memory_usage_pct), `已用 ${formatBytes(ov.memory_used)} / 共 ${formatBytes(ov.memory_total)} / 可用 ${formatBytes(ov.memory_available)}`],
    ["连接数合计", ov.conntrack_count ?? "-", `上限合计 ${ov.conntrack_max ?? "-"} · 使用率 ${fmtPct(ov.conntrack_usage_pct)}`],
    ["在线终端", `${ov.clients_online ?? 0}`, `共 ${ov.clients_total ?? 0} 条记录`],
    ["WAN 正常", `${ov.wan_ok ?? 0} / ${ov.wan_total ?? 0}`, "在线路由器互联网状态"],
    ["PPE0 / PPE1 平均", ppeText, ppeHint],
    ["设备总数", `${ov.devices_total ?? state.devices.length ?? 0}`, `已启用 ${ov.devices_enabled ?? "-"}`],
  ];
  $("overviewCards").innerHTML = cards.map(([label, value, hint]) => `
    <div class="card">
      <div class="label"><span>${escapeHtml(label)}</span></div>
      <div class="value">${escapeHtml(value)}</div>
      <div class="hint"><span>${escapeHtml(hint)}</span></div>
    </div>`).join("");
  $("aggregateCount").textContent = `共 ${ov.devices_total ?? state.devices.length} 台路由器`;

  const rows = Array.isArray(ov.devices) ? ov.devices : [];
  if (!rows.length) {
    $("aggregateBody").innerHTML = `<tr><td colspan="10" class="empty">暂无路由器，请在“接入”菜单添加</td></tr>`;
    return;
  }
  const statusMap = {
    online: "在线",
    error: "采集失败",
    never_polled: "未采集",
    disabled: "已停用",
    offline: "离线",
  };
  $("aggregateBody").innerHTML = rows.map((d) => {
    const online = d.last_status === "online";
    const merlinUrl = merlinAdminUrl(d);
    const statusClass = online ? "online" : (d.last_status === "error" || d.last_status === "offline" ? "offline" : "");
    const wanUp = ["connected", "up", "online"].includes(String(d.wan_status || "").trim().toLowerCase());
    const wan = d.wan_status
      ? (wanUp
        ? `<span class="signal-good">Link Up</span>`
        : `<span class="signal-bad">Link Down</span>`)
      : (d.wan_internet === true
        ? `<span class="signal-good">Link Up</span>`
        : `<span class="signal-bad">Link Down</span>`);
    return `<tr>
      <td><button class="link-btn" data-device-id="${escapeHtml(d.id)}">${escapeHtml(d.name || d.id)}</button>
        <div class="muted">${escapeHtml(d.gateway_ip || d.base_url || "-")}</div>
        ${merlinUrl ? `<div><a class="ext-link" href="${escapeHtml(merlinUrl)}" target="_blank" rel="noopener noreferrer">打开梅林后台 ↗</a></div>` : ""}</td>
      <td><span class="status-dot"><span class="dot ${statusClass}"></span>${escapeHtml(statusMap[d.last_status] || d.last_status || "-")}</span></td>
      <td>${escapeHtml(d.model || "-")}<div class="muted">${escapeHtml(d.firmware || "-")}</div></td>
      <td>${fmtPct(d.cpu_usage_pct)}</td>
      <td>${fmtPct(d.memory_usage_pct)}<div class="muted">${formatBytes(d.memory_used)} / ${formatBytes(d.memory_total)}</div></td>
      <td>${escapeHtml(d.conntrack_count ?? "-")}<div class="muted">/ ${escapeHtml(d.conntrack_max ?? "-")}</div></td>
      <td>${escapeHtml(d.clients_online ?? "-")}<div class="muted">共 ${escapeHtml(d.clients_total ?? "-")}</div></td>
      <td>${wan}</td>
      <td>${escapeHtml(d.last_ts || "-")}${d.error ? `<div class="muted signal-bad">${escapeHtml(d.error)}</div>` : ""}</td>
      <td title="${escapeHtml(d.wan_role_note || "")}">${escapeHtml(d.wan_role || "-")}</td>
    </tr>`;
  }).join("");
}

function renderAllModePlaceholders() {
  const msg = "总览模式下请先在顶部下拉菜单选择一台路由器";
  $("portsCount").textContent = "";
  $("portsBody").innerHTML = `<tr><td colspan="9" class="empty">${msg}</td></tr>`;
  $("wifiView").innerHTML = `<div class="empty">${msg}</div>`;
}

const WIFI_CHANNELS = {
  "2.4G": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13],
  "5G": [36, 40, 44, 48, 52, 56, 60, 64, 100, 104, 108, 112, 116, 120, 124, 128, 132, 136, 140, 149, 153, 157, 161, 165],
};

function populateWifiChannels(band, current) {
  const select = $("wifiChannel");
  if (!select) return;
  const channels = WIFI_CHANNELS[band] || WIFI_CHANNELS["2.4G"];
  const currentStr = current === null || current === undefined ? "" : String(current).trim();
  const options = [`<option value="auto">自动</option>`];
  const known = new Set(["auto"]);
  if (currentStr && currentStr !== "auto" && !channels.map(String).includes(currentStr)) {
    options.push(`<option value="${escapeHtml(currentStr)}">${escapeHtml(currentStr)}（当前）</option>`);
    known.add(currentStr);
  }
  channels.forEach((ch) => {
    options.push(`<option value="${ch}">${ch}</option>`);
    known.add(String(ch));
  });
  select.innerHTML = options.join("");
  select.value = known.has(currentStr) ? currentStr : "auto";
}

function renderPortStatus(d) {
  const box = $("portStatus");
  if (!box) return;
  const allPorts = Array.isArray(d.ports) ? d.ports : [];
  const physical = allPorts.filter((p) => !["cpu", "bridge", "wifi"].includes(String(p.kind || "").toLowerCase()));
  if (!physical.length) {
    box.innerHTML = `<div class="port-title">物理网口 <span class="muted">未识别到物理网口</span></div>`;
    return;
  }
  const svg = `<svg class="rj45" viewBox="0 0 28 22" aria-hidden="true"><rect x="2" y="2" width="24" height="18" rx="3" fill="none" stroke="currentColor" stroke-width="2"/><path d="M7 7h14v5h-3v-2h-2v2h-2v-2h-2v2H9v-2H7z" fill="currentColor"/><path d="M8 17h2M13 17h2M18 17h2" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg>`;
  const upCount = physical.filter((p) => p.carrier === true || p.link === "up").length;
  const chips = physical.map((p) => {
    const up = p.carrier === true || p.link === "up";
    const speed = p.speed_mbps ? `${p.speed_mbps} Mbps` : "";
    const label = p.label || p.name || "-";
    const kind = p.kind ? String(p.kind).toUpperCase() : "";
    const tip = `${label}${kind ? ` (${kind})` : ""} · ${up ? "已连接" : "未连接"}${speed ? ` · ${speed}` : ""}`;
    return `<div class="port-chip ${up ? "up" : "down"}" title="${escapeHtml(tip)}">
      <span class="port-icon">${svg}</span>
      <span class="port-text"><strong>${escapeHtml(label)}</strong><span>${up ? "已连接" : "未连接"}${speed ? ` · ${escapeHtml(speed)}` : ""}</span></span>
    </div>`;
  }).join("");
  box.innerHTML = `<div class="port-title">物理网口 <span class="muted">${physical.length} 个 · 已连接 ${upCount} 个</span></div><div class="port-row">${chips}</div>`;
}

function renderUSBWANOverview(d) {
  const panel = $("usbWanPanel");
  const box = $("usbWanInfo");
  const badge = $("usbWanBadge");
  if (!panel || !box) return;
  const usbCfg = d.usb_wan || {};
  const features = d.features || {};
  const supported = usbCfg.supported === true || features.usb_wan_supported === true;
  panel.classList.toggle("hidden", !supported);
  if (!supported) return;
  const ports = Array.isArray(d.ports) ? d.ports : [];
  const port = ports.find((p) => String(p.kind || "").toLowerCase() === "usb_wan")
    || ports.find((p) => p.name === (usbCfg.ifname || "usb0"));
  if (!port) {
    if (badge) {
      badge.textContent = "未接入";
      badge.className = "badge";
    }
    const isMerlin = usbCfg.platform === "merlin" || usbCfg.section === "USB_WAN" && usbCfg.manager === "merlin";
    const defaultDriver = isMerlin
      ? "cdc_ether / rndis_host / qmi_wwan"
      : "kmod-usb-net-rndis 已安装";
    const rows = [];
    if (typeof usbCfg.configured === "boolean") {
      rows.push(["第二 WAN 配置", () => escapeHtml(usbCfg.configured
        ? `已配置为 USB_WAN（${usbCfg.proto || "dhcp"}${usbCfg.auto ? " · 自动故障转移" : ""}）`
        : "未配置")]);
    }
    rows.push(["驱动", () => escapeHtml(usbCfg.driver || defaultDriver)]);
    rows.push(["目标接口", () => escapeHtml(usbCfg.ifname || "usb0")]);
    rows.push(["状态", () => "未检测到 USB 网卡（插入 USB 网卡 / 调制解调器后显示速率与流量）"]);
    box.innerHTML = kv({}, rows);
    return;
  }
  const up = port.carrier === true || port.link === "up";
  if (badge) {
    badge.textContent = up ? "已连接" : "未连接";
    badge.className = up ? "badge ok" : "badge err";
  }
  box.innerHTML = kv(port, [
    ["状态", "link", (v, p) => escapeHtml((p.carrier === true || v === "up") ? "已连接" : "未连接")],
    ["接口 / 设备", "name", (v) => escapeHtml(`USB_WAN · ${v || "usb0"}`)],
    ["协商速率", "speed_mbps", (v) => escapeHtml(v ? `${v} Mbps${port.duplex ? ` / ${port.duplex}` : ""}` : "未报告")],
    ["MAC", "mac"],
    ["IPv4", "ipv4", (v) => escapeHtml(v || "-")],
    ["实时速率", "rx_rate_bps", (v, p) => escapeHtml(`↓ ${formatRate(p.rx_rate_bps)} / ↑ ${formatRate(p.tx_rate_bps)}`)],
    ["累计流量", "rx_bytes", (v, p) => escapeHtml(`↓ ${formatBytes(p.rx_bytes)} / ↑ ${formatBytes(p.tx_bytes)}`)],
    ["驱动", () => escapeHtml(usbCfg.driver || "rndis_host（kmod-usb-net-rndis）")],
  ]);
}

function renderFeaturesOverview(d) {
  const panel = $("featuresPanel");
  const box = $("featuresInfo");
  if (!panel || !box) return;
  const f = d.features || {};
  const rows = [];
  if (f.flow_offloading_supported) {
    rows.push(["快速转发引擎", "fastpath_engine", () => {
      if (!f.flow_offloading_enabled) return escapeHtml("未启用");
      const engine = String(f.fastpath_engine || "flow_offloading");
      const labels = {
        flow_offloading: "Flow offloading",
        flow_offloading_hw: "Flow offloading（硬件加速）",
        mediatek_hnat: "MediaTek HNAT",
        fast_classifier: "Fast Classifier",
        shortcut_fe_cm: "Shortcut-FE",
      };
      return escapeHtml(`${labels[engine] || engine} · 已启用`);
    }]);
  }
  if (f.fullcone_supported) {
    rows.push(["全锥形 NAT", "fullcone_name", () => {
      if (Number(f.fullcone_mode) === 2) return escapeHtml("Boardcom Fullcone · 已启用");
      if (Number(f.fullcone_mode) === 1) return escapeHtml("xt_FULLCONENAT · 已启用");
      return escapeHtml("未启用");
    }]);
  }
  if (f.reno_supported || f.tcp_congestion_control) {
    rows.push(["TCP 拥塞控制", "tcp_congestion_control", () => {
      const cur = String(f.tcp_congestion_control || "").trim().toUpperCase();
      let text = cur || "-";
      if (f.reno_supported && cur !== "RENO") text += " · RENO 可用";
      return escapeHtml(text);
    }]);
  }
  panel.classList.toggle("hidden", rows.length === 0);
  if (!rows.length) return;
  box.innerHTML = kv(f, rows);
}

function renderOverview() {
  const d = data();
  if (!d) return;
  const dev = d.device || {};
  const sys = d.system || {};
  const mem = sys.memory || {};
  const conntrack = sys.conntrack || {};
  const hnat = d.hnat || {};
  const ppe = Array.isArray(hnat.ppe) ? hnat.ppe : [];
  const clients = d.clients || [];
  const onlineClients = clients.filter((c) => c.online !== false).length;
  const load = Array.isArray(sys.load) ? sys.load.join(" / ") : "-";
  const ppeText = ppe.length ? ppe.map((p) => fmtPct(p.usage_pct)).join(" / ") : "-";
  const ppeHint = ppe.length
    ? ppe.map((p) => `PPE${p.id}: ${p.bound}/${p.total}`).join(" · ")
    : (hnat.supported === false ? "未检测到 HNAT 统计" : "暂无 PPE 数据");

  const cores = Array.isArray(sys.cpu_per_core_pct) && sys.cpu_per_core_pct.length
    ? `每核 ${sys.cpu_per_core_pct.map((v) => fmtPct(v)).join(" / ")}`
    : `${dev.cpu_cores ?? "-"} 核`;
  const cards = [
    ["CPU 使用率", fmtPct(sys.cpu_usage_pct), `负载 ${load} · ${cores}`],
    ["内存使用", fmtPct(mem.usage_pct), `已用 ${formatBytes(mem.used)} / 可用 ${formatBytes(mem.available)} / 共 ${formatBytes(mem.total)}`],
    ["连接数", conntrack.count ?? "-", `上限 ${conntrack.max ?? "-"} · 使用率 ${fmtPct(conntrack.usage_pct)}`],
    ["PPE0 / PPE1", ppeText, ppeHint],
    ["在线终端", `${onlineClients}`, `共 ${clients.length} 条记录`],
    ["运行时长", fmtUptime(dev.uptime_sec), dev.model || "-"],
  ];
  $("overviewCards").innerHTML = cards.map(([label, value, hint]) => `
    <div class="card">
      <div class="label"><span>${escapeHtml(label)}</span></div>
      <div class="value">${escapeHtml(value)}</div>
      <div class="hint"><span>${escapeHtml(hint)}</span></div>
    </div>`).join("");

  $("deviceInfo").innerHTML = kv(dev, [
    ["路由器名称", "name"],
    ["路由器型号", "model"],
    ["主机名", "hostname"],
    ["处理器型号", "soc", (v, o) => escapeHtml([
      v,
      o.cpu_model,
      o.cpu_cores ? `${o.cpu_cores} 核` : "",
    ].filter(Boolean).join(" · "))],
    ["系统版本", "firmware"],
    ["发行版", "distro"],
    ["版本号", "revision"],
    ["内核", "kernel"],
    ["架构", "arch"],
    ["LAN IP", "lan_ip"],
    ["MAC", "mac"],
    ["运行时长", "uptime_sec", fmtUptime],
  ]) + (() => {
    const url = merlinAdminUrl(dev);
    return url
      ? `<div class="k">管理后台</div><div class="v"><a class="ext-link" href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">打开梅林后台 ↗</a></div>`
      : "";
  })();

  $("systemInfo").innerHTML = kv(sys, [
    ["CPU 使用率", "cpu_usage_pct", (v, o) => escapeHtml(
      `${fmtPct(v)}${Array.isArray(o.cpu_per_core_pct) && o.cpu_per_core_pct.length
        ? `（每核 ${o.cpu_per_core_pct.map((x) => fmtPct(x)).join(" / ")}）` : ""}`
    )],
    ["系统负载", "load", (v) => escapeHtml(Array.isArray(v) ? v.join(" / ") : "-")],
    ["内存", "memory", (m) => {
      m = m || {};
      return escapeHtml(
        `${fmtPct(m.usage_pct)} · 已用 ${formatBytes(m.used)} / 可用 ${formatBytes(m.available)} / 共 ${formatBytes(m.total)}`
      );
    }],
    ["Swap", "memory", (m) => m && m.swap_total
      ? escapeHtml(`${formatBytes(m.swap_free)} 可用 / ${formatBytes(m.swap_total)}`)
      : "未启用"],
    ["存储 (overlay)", "storage", (s) => {
      s = s || {};
      return escapeHtml(
        `${fmtPct(s.usage_pct)} · 已用 ${formatBytes(s.used)} / 可用 ${formatBytes(s.available)} / 共 ${formatBytes(s.total)}（${s.mount || "-"}）`
      );
    }],
    ["连接数", "conntrack", (c) => {
      c = c || {};
      return escapeHtml(`${c.count ?? "-"} / ${c.max ?? "-"}（${fmtPct(c.usage_pct)}）`);
    }],
    ["TCP / UDP", "sockstat", (s) => {
      s = s || {};
      return escapeHtml(`TCP ${s.tcp_inuse ?? "-"}（TIME_WAIT ${s.tcp_tw ?? "-"}）· UDP ${s.udp_inuse ?? "-"}`);
    }],
    ["HNAT 加速", "hnat_src", () => {
      const h = d.hnat || {};
      if (!h.supported) return "不支持或未检测到";
      return escapeHtml(`${h.enabled ? "已启用" : "未启用"} · ${h.ppe_count ?? ppe.length} 个 PPE`);
    }],
    ["路由器插件", "agent_src", () => {
      const a = d.agent || {};
      return escapeHtml(`v${a.version || "-"} · ${a.listen || "-"} · 写操作${a.allow_write ? "开启" : "关闭"} · 运行 ${fmtUptime(a.uptime_sec)}`);
    }],
  ]);

  renderPortStatus(d);
  renderUSBWANOverview(d);
  renderFeaturesOverview(d);

  const hnatBadge = $("hnatBadge");
  if (!hnat.supported) {
    hnatBadge.textContent = "不支持";
    hnatBadge.className = "badge";
  } else if (hnat.enabled) {
    hnatBadge.textContent = "已启用";
    hnatBadge.className = "badge ok";
  } else {
    hnatBadge.textContent = "未启用";
    hnatBadge.className = "badge err";
  }
  if (!ppe.length) {
    $("ppeView").innerHTML = `<div class="empty">${escapeHtml(hnat.note || "暂无 PPE 使用率数据")}</div>`;
  } else {
    $("ppeView").innerHTML = ppe.map((p) => {
      const pct = Math.max(0, Math.min(100, Number(p.usage_pct) || 0));
      return `
        <div class="ppe-row">
          <div class="ppe-head">
            <strong>PPE${escapeHtml(p.id)}</strong>
            <span class="muted">已绑定 ${escapeHtml(p.bound ?? "-")} / 总条目 ${escapeHtml(p.total ?? "-")} · 使用率 ${fmtPct(p.usage_pct)}</span>
          </div>
          <div class="bar"><div class="bar-fill" style="width:${pct}%"></div></div>
        </div>`;
    }).join("") + (hnat.note ? `<p class="muted">${escapeHtml(hnat.note)}</p>` : "");
  }

  const wan = d.wan || {};
  const upstreamIp = String(wan.gateway || "").trim();
  const devices = Array.isArray(state.devices) ? state.devices : [];
  const upstream = upstreamIp ? devices.find((item) => {
    if (item.id === state.deviceId) return false;
    const gw = String(item.gateway_ip || "").trim();
    if (gw === upstreamIp) return true;
    const base = String(item.base_url || "");
    return base.includes(`//${upstreamIp}:`) || base.includes(`//${upstreamIp}/`);
  }) : null;
  const wanStatusUp = (value) => ["connected", "up", "online"].includes(String(value || "").trim().toLowerCase());
  const wanRows = [
    ["状态", "status", (v) => wanStatusUp(v)
      ? `<span class="signal-good">Link Up</span>`
      : `<span class="signal-bad">Link Down</span>`],
    ["互联网", "internet", (v) => v ? `<span class="signal-good">正常</span>` : `<span class="signal-bad">异常</span>`],
    ["协议", "proto"],
    ["WAN IP", "ip"],
    ["网关", "gateway"],
  ];
  if (upstream && upstreamIp) {
    wanRows.push(["上级设备", "gateway", () => escapeHtml(`${upstream.name || upstream.hostname || "上级路由器"} ${upstreamIp}`)]);
  }
  wanRows.push(
    ["DNS", "dns", (v) => escapeHtml(Array.isArray(v) && v.length ? v.join(", ") : "-")],
    ["接口设备", "device"],
    ["运行时长", "uptime_sec", fmtUptime],
    ["备注", "note", (v) => escapeHtml(v || "-")],
  );
  $("wanInfo").innerHTML = kv(wan, wanRows);
}

function renderPorts() {
  if (isAllMode()) {
    renderAllModePlaceholders();
    return;
  }
  const d = data();
  const ports = d ? (d.ports || []) : [];
  $("portsCount").textContent = `${ports.length} 个接口`;
  if (!ports.length) {
    $("portsBody").innerHTML = `<tr><td colspan="9" class="empty">暂无网口数据</td></tr>`;
    return;
  }
  const kindLabel = { lan: "LAN", wan: "WAN", usb_wan: "USB_WAN", cpu: "CPU 内部口", bridge: "网桥", wifi: "Wi-Fi" };
  $("portsBody").innerHTML = ports.map((p) => {
    const up = p.carrier === true || p.link === "up";
    const speed = p.speed_mbps
      ? `${p.speed_mbps} Mbps${p.duplex ? ` / ${p.duplex}` : ""}`
      : (p.wireless_rate_mbps ? `${p.wireless_rate_mbps} Mbps（无线）` : "—");
    return `<tr>
      <td><strong>${escapeHtml(p.label || p.name)}</strong><div class="muted">${escapeHtml(p.name)}${p.ssid ? ` · ${escapeHtml(p.ssid)}` : ""}</div></td>
      <td>${escapeHtml(kindLabel[p.kind] || p.kind || "-")}</td>
      <td><span class="status-dot"><span class="dot ${up ? "online" : "offline"}"></span>${escapeHtml(up ? "已连接" : (p.link || "down"))}</span></td>
      <td>${escapeHtml(speed)}</td>
      <td><span>${escapeHtml(p.mac)}</span>${p.ipv4 ? `<div class="muted">${escapeHtml(p.ipv4)}</div>` : ""}</td>
      <td>${formatBytes(p.rx_bytes)}<div class="muted">${escapeHtml(p.rx_packets ?? 0)} 包</div></td>
      <td>${formatBytes(p.tx_bytes)}<div class="muted">${escapeHtml(p.tx_packets ?? 0)} 包</div></td>
      <td>↓ ${formatRate(p.rx_rate_bps)}<div class="muted">↑ ${formatRate(p.tx_rate_bps)}</div></td>
      <td class="${(p.rx_errs || p.tx_errs) ? "signal-bad" : "muted"}">${escapeHtml(p.rx_errs ?? 0)} / ${escapeHtml(p.tx_errs ?? 0)}</td>
    </tr>`;
  }).join("");
}

function renderClients() {
  const allMode = isAllMode();
  let clients = [];
  if (allMode) {
    const ov = state.overview || {};
    clients = Array.isArray(ov.clients) ? ov.clients : [];
  } else {
    const d = data();
    clients = d ? (d.clients || []) : [];
  }
  $("clientsCount").textContent = `${clients.length} 台`;
  if (!clients.length) {
    $("clientsBody").innerHTML = `<tr><td colspan="${allMode ? 10 : 9}" class="empty">${allMode ? "菊花链网络中暂无已连接终端" : "暂无终端数据"}</td></tr>`;
    return;
  }
  const sourceMap = new Map();
  if (allMode) {
    const overviewDevices = Array.isArray((state.overview || {}).devices) ? state.overview.devices : [];
    overviewDevices.forEach((dev) => sourceMap.set(String(dev.id || ""), dev));
  }
  $("clientsBody").innerHTML = clients.map((c) => {
    const rssi = c.wired ? "有线" : (c.rssi_dbm ?? "-");
    const rate = c.wired
      ? `${c.tx_rate_mbps || "-"} Mbps`
      : `收 ${c.rx_rate_mbps ?? "-"} / 发 ${c.tx_rate_mbps ?? "-"} Mbps`;
    const hasTraffic = c.rx_bytes !== undefined || c.tx_bytes !== undefined;
    const rxBytes = Number(c.rx_bytes) || 0;
    const txBytes = Number(c.tx_bytes) || 0;
    const traffic = hasTraffic
      ? `<span class="signal-good">↓ ${formatBytes(rxBytes)}</span><div class="muted">↑ ${formatBytes(txBytes)} · 合计 ${formatBytes(rxBytes + txBytes)}</div>`
      : "-";
    const mac = escapeHtml(c.mac || "");
    const ip = escapeHtml(c.ip || "");
    const vendorText = c.mac_randomized
      ? "随机 MAC（本地管理地址）"
      : (c.vendor || c.vendor_display || "");
    const identityHtml = c.recognized_name
      ? `<div class="muted client-vendor">识别：${escapeHtml(c.recognized_name)}</div>`
      : (vendorText ? `<div class="muted client-vendor">厂商：${escapeHtml(vendorText)}</div>` : "");
    let sourceCell = "";
    let actionCell = "";
    if (allMode) {
      const sourceId = String(c.source_device_id || "");
      const source = sourceMap.get(sourceId);
      const sourceName = c.source_device_name || (source && source.name) || sourceId || "-";
      const sourceAddr = source ? (source.gateway_ip || source.base_url || "") : "";
      sourceCell = `<td class="all-clients-col"><strong>${escapeHtml(sourceName)}</strong>${sourceAddr ? `<div class="muted">${escapeHtml(sourceAddr)}</div>` : ""}</td>`;
      actionCell = `<td><button type="button" class="btn small" data-goto-device="${escapeHtml(sourceId)}" ${sourceId ? "" : "disabled"}>查看路由器</button></td>`;
    } else {
      actionCell = `<td>${c.bound
        ? `<button type="button" class="btn small bind-btn bound" data-bind-mac="${mac}" data-bind-ip="${ip}" data-bound="1">已绑定 · 解绑</button>`
        : `<button type="button" class="btn small bind-btn" data-bind-mac="${mac}" data-bind-ip="${ip}" data-bound="0" ${c.ip ? "" : "disabled"}>绑定 IP</button>`}</td>`;
    }
    return `<tr>
      <td><div>${escapeHtml(c.name || "未命名")}</div>${identityHtml}</td>
      <td>${ip}</td>
      ${sourceCell}
      <td>${mac}</td>
      <td>${escapeHtml(c.connection || "-")}</td>
      <td class="${signalClass(c.rssi_dbm)}">${escapeHtml(rssi)}</td>
      <td>${escapeHtml(rate)}</td>
      <td>${traffic}</td>
      <td><span class="status-dot"><span class="dot ${c.online === false ? "offline" : "online"}"></span>${c.online === false ? "离线" : "在线"}</span></td>
      ${actionCell}
    </tr>`;
  }).join("");
}

function syncWifiFormFromRadios(radios) {
  const bandSel = $("wifiBand");
  const chSel = $("wifiChannel");
  if (!bandSel || !chSel) return;
  const band = bandSel.value || "2.4G";
  if (chSel.dataset.touched === "1") return;
  const radio = radios.find((w) => String(w.band || "") === band) || null;
  const current = radio && radio.channel !== undefined && radio.channel !== null ? radio.channel : "auto";
  populateWifiChannels(band, current);
}

function renderWifi() {
  if (isAllMode()) {
    renderAllModePlaceholders();
    return;
  }
  const d = data();
  const radios = d ? (d.wifi || []) : [];
  if (d) syncWifiFormFromRadios(radios);
  if (!radios.length) {
    $("wifiView").innerHTML = `<div class="empty">暂无 Wi-Fi 数据</div>`;
    return;
  }
  $("wifiView").innerHTML = radios.map((w) => `
    <div class="node-card">
      <div class="node-role"><span>${escapeHtml(w.band || "-")} · ${escapeHtml(w.ifname || "-")}</span></div>
      <div class="node-name"><span>${escapeHtml(w.ssid || "(未命名)")}</span></div>
      <div class="node-meta">
        <span>状态：${w.enabled ? "开启" : "关闭"}${w.mode ? ` · ${escapeHtml(w.mode)}` : ""}</span>
        <span>信道：${escapeHtml(w.channel ?? "-")} / ${escapeHtml(w.width ?? "-")}</span>
        <span>加密：${escapeHtml(w.security ?? "-")}</span>
        <span>终端：${escapeHtml(w.clients ?? "-")}</span>
        ${w.txpower_dbm ? `<span>发射功率：${escapeHtml(w.txpower_dbm)} dBm</span>` : ""}
        ${w.bitrate_mbps ? `<span>协商速率：${escapeHtml(w.bitrate_mbps)} Mbps</span>` : ""}
        <span>设备：${escapeHtml(w.device || "-")}</span>
      </div>
    </div>`).join("");
}

function meshIdentityAddrs(d) {
  const addrs = new Set();
  const add = (v) => { const s = String(v || "").trim(); if (s) addrs.add(s); };
  add(d.gateway_ip);
  add(d.lan_ip);
  if (d.base_url) {
    add(d.base_url);
    try { add(new URL(String(d.base_url)).hostname); } catch { /* ignore invalid URL */ }
  }
  return addrs;
}

function renderMeshAll(standardEl, summaryEl, viewEl, hintEl) {
  const ov = state.overview || {};
  const devices = Array.isArray(ov.devices) ? ov.devices.filter((d) => d && typeof d === "object") : [];
  standardEl.textContent = "全网设备拓扑";
  if (!devices.length) {
    summaryEl.innerHTML = "";
    viewEl.innerHTML = `<div class="empty">暂无路由器设备，请在“接入”菜单添加设备</div>`;
    if (hintEl) hintEl.textContent = "";
    return;
  }
  const byId = new Map(devices.map((d) => [String(d.id || ""), d]));
  const addrToId = new Map();
  devices.forEach((d) => {
    const id = String(d.id || "");
    meshIdentityAddrs(d).forEach((addr) => { if (!addrToId.has(addr)) addrToId.set(addr, id); });
  });
  const parentOf = new Map();
  devices.forEach((d) => {
    const id = String(d.id || "");
    let parent = String(d.wan_upstream_id || "").trim();
    if (!parent || parent === id || !byId.has(parent)) {
      parent = "";
      const gw = String(d.wan_gateway || "").trim();
      if (gw && addrToId.has(gw) && addrToId.get(gw) !== id) parent = addrToId.get(gw);
    }
    if (parent && parent !== id) parentOf.set(id, parent);
  });
  devices.forEach((d) => {
    const id = String(d.id || "");
    if (!parentOf.has(id)) return;
    const seen = new Set([id]);
    let cur = parentOf.get(id);
    while (cur) {
      if (seen.has(cur)) { parentOf.delete(id); break; }
      seen.add(cur);
      cur = parentOf.get(cur);
    }
  });
  const childrenOf = new Map();
  devices.forEach((d) => {
    const id = String(d.id || "");
    const pid = parentOf.get(id);
    if (pid && byId.has(pid)) {
      if (!childrenOf.has(pid)) childrenOf.set(pid, []);
      childrenOf.get(pid).push(d);
    }
  });
  const roots = devices.filter((d) => !parentOf.has(String(d.id || "")));
  const onlineCount = devices.filter((d) => d.last_status === "online").length;
  const qmeshAgents = devices.flatMap((d) => (Array.isArray(d.mesh_agents) ? d.mesh_agents : []));
  summaryEl.innerHTML = [
    `<span class="chip">纳管设备 <b>${devices.length}</b></span>`,
    `<span class="chip">在线 <b>${onlineCount} / ${devices.length}</b></span>`,
    `<span class="chip">上联关系 <b>${devices.length - roots.length}</b></span>`,
    `<span class="chip">Q-Mesh 子节点 <b>${qmeshAgents.length}</b></span>`,
  ].join("");

  const statusMap = {
    online: "在线",
    error: "采集失败",
    never_polled: "未采集",
    disabled: "已停用",
    offline: "离线",
  };
  const statusText = (d) => statusMap[d.last_status] || d.last_status || "未采集";
  const roleBadge = (d) => {
    if (d.last_status !== "online") {
      return `<span class="topo-role offline">${escapeHtml(statusText(d))} · 无最新上联数据</span>`;
    }
    const role = String(d.wan_role || "").trim();
    if (role === "国王") return `<span class="topo-role king">国王 · 网络根节点</span>`;
    if (role === "士兵") return `<span class="topo-role soldier">士兵 · 下联子路由</span>`;
    if (role === "战车") return `<span class="topo-role chariot">战车 · 二级下联路由</span>`;
    return `<span class="topo-role">在线 · 未识别层级</span>`;
  };
  const deviceCard = (d) => {
    const id = String(d.id || "");
    const online = d.last_status === "online";
    const dotCls = online ? "online" : (d.last_status === "error" || d.last_status === "offline" ? "offline" : "");
    const addr = d.lan_ip
      ? `LAN ${d.lan_ip}`
      : (d.gateway_ip || d.base_url || "-");
    const gw = String(d.wan_gateway || "").trim();
    const upName = String(d.wan_upstream_name || "").trim();
    const upManaged = parentOf.has(id);
    const linkText = gw
      ? (upManaged ? `WAN 上联 ${gw}${upName ? ` → ${upName}` : ""}` : `WAN 上联 ${gw}（未纳管 / 上游网络）`)
      : "";
    const name = String(d.name || id);
    const model = String(d.model || d.firmware || "").trim();
    const showModel = model && model !== "-" && !name.toLowerCase().includes(model.toLowerCase());
    const roleText = String(d.wan_role || "").trim();
    const note = String(d.wan_role_note || "").trim();
    const showNote = note && note !== "-" && note !== roleText && note !== "国王";
    return `<div class="topo-card ${online ? "" : "offline"}">
      <div class="topo-card-head">
        <span class="status-dot"><span class="dot ${dotCls}"></span>${escapeHtml(statusText(d))}</span>
        ${roleBadge(d)}
      </div>
      <div class="topo-card-title">
        <button type="button" class="link-btn topo-device-link" data-mesh-device-id="${escapeHtml(id)}">${escapeHtml(name)}</button>
        ${showModel ? `<span class="muted">${escapeHtml(model)}</span>` : ""}
      </div>
      <div class="topo-card-meta">
        <span>${escapeHtml(addr)}</span>
        ${linkText ? `<span>${escapeHtml(linkText)}</span>` : ""}
        ${online && d.clients_online !== undefined ? `<span>在线终端 ${escapeHtml(d.clients_online)}</span>` : ""}
        ${online && d.cpu_usage_pct !== undefined ? `<span>CPU ${escapeHtml(fmtPct(d.cpu_usage_pct))}</span>` : ""}
      </div>
      ${showNote ? `<div class="topo-card-note">${escapeHtml(note)}</div>` : ""}
      ${d.error ? `<div class="topo-card-error">${escapeHtml(d.error)}</div>` : ""}
    </div>`;
  };
  const agentCard = (a, parentName) => {
    const st = String(a.status || "online");
    const online = st.toLowerCase() === "online";
    return `<div class="topo-agent ${online ? "" : "offline"}">
      <div class="topo-agent-head">
        <span class="topo-agent-name">${escapeHtml(a.name || a.model || a.id || "Mesh 子节点")}</span>
        <span class="topo-role qmesh">Q-Mesh 子节点 · ${online ? "在线" : escapeHtml(st)}</span>
      </div>
      <div class="topo-card-meta">
        <span>${escapeHtml(a.model || "-")}</span>
        <span>IP ${escapeHtml(a.ip || "-")}</span>
        ${a.backhaul ? `<span>回程 ${escapeHtml(a.backhaul)}</span>` : ""}
        ${a.rssi_dbm !== null && a.rssi_dbm !== undefined ? `<span class="${signalClass(a.rssi_dbm)}">信号 ${escapeHtml(a.rssi_dbm)} dBm</span>` : ""}
        ${a.clients !== undefined ? `<span>终端 ${escapeHtml(a.clients)}</span>` : ""}
        <span class="muted">挂在 ${escapeHtml(parentName || "-")} 下</span>
      </div>
    </div>`;
  };
  const renderBranch = (d, ancestors) => {
    const id = String(d.id || "");
    const kids = (childrenOf.get(id) || []).filter((k) => !ancestors.has(String(k.id || "")));
    const agents = Array.isArray(d.mesh_agents) ? d.mesh_agents : [];
    if (!kids.length && !agents.length) return `<div class="topo-node">${deviceCard(d)}</div>`;
    const nextAnc = new Set(ancestors);
    nextAnc.add(id);
    return `<div class="topo-node has-children">
      ${deviceCard(d)}
      <div class="topo-children">
        ${kids.map((k) => `<div class="topo-branch"><div class="topo-edge">WAN 下联</div>${renderBranch(k, nextAnc)}</div>`).join("")}
        ${agents.map((a) => `<div class="topo-branch"><div class="topo-edge qmesh">Q-Mesh 回程</div><div class="topo-node">${agentCard(a, d.name)}</div></div>`).join("")}
      </div>
    </div>`;
  };
  const groups = roots.map((r) => {
    const id = String(r.id || "");
    const hasChildren = (childrenOf.get(id) || []).length > 0 || (Array.isArray(r.mesh_agents) && r.mesh_agents.length > 0);
    return `<div class="topo-group ${hasChildren ? "wide" : ""}">${renderBranch(r, new Set())}</div>`;
  }).join("");
  viewEl.innerHTML = `<div class="topo-forest">${groups}</div>`;
  if (hintEl) {
    hintEl.textContent = "总览模式直接按管理端采集到的 WAN 上联网关与 Q-Mesh 子节点绘制设备关系；点击设备名称可切换到该设备详情。离线或未上报 WAN 的设备没有上级关系时单独显示。";
  }
}

function renderMesh() {
  const standardEl = $("meshStandard");
  const summaryEl = $("meshSummary");
  const viewEl = $("meshView");
  const hintEl = $("meshHint");
  if (!standardEl || !summaryEl || !viewEl) return;
  if (isAllMode()) {
    renderMeshAll(standardEl, summaryEl, viewEl, hintEl);
    return;
  }
  const d = data();
  const mesh = d ? (d.mesh || {}) : {};
  standardEl.textContent = mesh.standard || "Q-Mesh / Mesh 拓扑";
  const controller = mesh.controller && typeof mesh.controller === "object" ? mesh.controller : null;
  const agents = Array.isArray(mesh.agents) ? mesh.agents : [];
  const nodes = [];
  if (controller) nodes.push({ ...controller, role: "Controller 主节点" });
  agents.forEach((a) => { if (a && typeof a === "object") nodes.push({ ...a, role: "Q-Mesh 子节点 / Agent" }); });
  const onlineAgents = agents.filter((a) => String((a && a.status) || "online").toLowerCase() === "online").length;
  const supported = !!mesh.supported || agents.length > 0;
  summaryEl.innerHTML = [
    `<span class="chip">Q-Mesh <b>${supported ? "已检测" : "未检测到子节点"}</b></span>`,
    `<span class="chip">拓扑节点 <b>${nodes.length || 0}</b></span>`,
    `<span class="chip">在线子节点 <b>${onlineAgents}</b></span>`,
    controller ? `<span class="chip">本机角色 <b>${agents.length ? "Controller 主节点" : "单机占位"}</b></span>` : "",
  ].filter(Boolean).join("");
  if (!nodes.length) {
    viewEl.innerHTML = `<div class="empty">暂无 Q-Mesh 节点数据</div>`;
  } else {
    viewEl.innerHTML = nodes.map((n) => `
      <div class="node-card">
        <div class="node-role"><span>${escapeHtml(n.role || "-")}</span></div>
        <div class="node-name"><span>${escapeHtml(n.name || n.model || n.id || "未命名节点")}</span></div>
        <div class="node-meta">
          <span>型号：${escapeHtml(n.model || "-")}</span>
          <span>IP：${escapeHtml(n.ip || "-")}</span>
          <span>状态：${escapeHtml(n.status || "-")}</span>
          <span>回程：${escapeHtml(n.backhaul || "-")}</span>
          ${n.rssi_dbm !== null && n.rssi_dbm !== undefined ? `<span class="${signalClass(n.rssi_dbm)}">回传信号：${escapeHtml(n.rssi_dbm)} dBm</span>` : ""}
          <span>下挂终端：${escapeHtml(n.clients ?? "-")}</span>
          ${n.uptime_sec ? `<span>运行：${fmtUptime(n.uptime_sec)}</span>` : ""}
        </div>
      </div>`).join("");
  }
  if (hintEl) {
    hintEl.textContent = supported
      ? "Q-Mesh 节点信息来自路由器插件采集，切换顶部设备可查看其他路由器的组网状态。"
      : "当前设备插件只返回单机 Mesh 占位数据（未检测到 Q-Mesh 子节点）；Q-Mesh 拓扑需要固件启用 Q-Mesh/兼容 Mesh 并升级插件采集。";
  }
}

const WAN_MODE_LABELS = {
  pppoe: "PPPoE 拨号",
  dhcp: "DHCP 动态获取",
  ap: "AP（关闭 WAN 协议）",
  static: "Static IP 静态地址",
  usb_wan: "USB_WAN（USB 网络共享）",
};

function updateWanModeFields() {
  const modeSel = $("wanMode");
  if (!modeSel) return;
  const mode = modeSel.value || "dhcp";
  $("wanPppoeFields").classList.toggle("hidden", mode !== "pppoe");
  $("wanStaticFields").classList.toggle("hidden", mode !== "static");
  $("wanApHint").classList.toggle("hidden", mode !== "ap");
  if ($("wanUsbHint")) $("wanUsbHint").classList.toggle("hidden", mode !== "usb_wan");
}

function renderNetworkSummary(payload) {
  const box = $("networkCurrent");
  if (!box || !payload) return;
  const wan = payload.wan || {};
  const lan = payload.lan || {};
  const dns = payload.dns || {};
  const runtime = (data() && data().wan) || {};
  const modeLabel = WAN_MODE_LABELS[wan.mode] || wan.proto || "-";
  let runtimeLabel = "暂无运行数据";
  if (runtime.status) {
    runtimeLabel = String(runtime.status);
    if (runtime.internet === true) runtimeLabel += " · 互联网正常";
    else if (runtime.internet === false) runtimeLabel += " · 互联网异常";
  }
  let dhcpRange = "未配置 DHCP";
  if (lan.dhcp_available) {
    dhcpRange = lan.dhcp_enabled
      ? `${lan.dhcp_start_ip || "-"} - ${lan.dhcp_end_ip || "-"}`
      : "已关闭";
  }
  const dnsList = Array.isArray(dns.servers) ? dns.servers : [];
  const dnsText = dnsList.length ? dnsList.join(", ") : "使用 WAN 自动 DNS";
  const usb = payload.usb_wan || {};
  let usbHtml = "";
  if (usb.supported) {
    const usbState = usb.configured ? (usb.auto ? "已启用" : "未启用") : "未配置";
    const usbLink = usb.present ? (usb.link === "up" ? "已连接" : "未连接") : "未检测到接口";
    usbHtml = `
      <div class="network-item">
        <span class="label">USB_WAN</span>
        <strong>${escapeHtml(usb.ifname || "usb0")} · ${escapeHtml(usbState)}</strong>
        <span class="sub">proto ${escapeHtml(usb.proto || "-")} · ${escapeHtml(usbLink)}${usb.driver ? ` · ${escapeHtml(usb.driver)}` : ""}</span>
      </div>`;
  }
  box.innerHTML = `
    <div class="network-summary">
      <div class="network-item">
        <span class="label">WAN 模式</span>
        <strong>${escapeHtml(modeLabel)}</strong>
        <span class="sub">proto ${escapeHtml(wan.proto || "-")} · 接口 ${escapeHtml(wan.ifname || "-")}</span>
      </div>
      <div class="network-item">
        <span class="label">WAN 运行状态</span>
        <strong>${escapeHtml(runtimeLabel)}</strong>
        <span class="sub">IP ${escapeHtml(runtime.ip || "-")} · 网关 ${escapeHtml(runtime.gateway || "-")}</span>
      </div>
      <div class="network-item">
        <span class="label">LAN 地址</span>
        <strong>${escapeHtml(lan.ipaddr || "-")}</strong>
        <span class="sub">子网掩码 ${escapeHtml(lan.netmask || "-")}</span>
      </div>
      <div class="network-item">
        <span class="label">DHCP 网段</span>
        <strong>${escapeHtml(dhcpRange)}</strong>
        <span class="sub">租期 ${escapeHtml(lan.leasetime || "-")}</span>
      </div>
      <div class="network-item">
        <span class="label">LAN DNS</span>
        <strong>${escapeHtml(dnsText)}</strong>
        <span class="sub">${lan.dhcp_enabled ? "由 dnsmasq 下发给局域网终端" : "DHCP 已关闭，仅路由器自身使用"}</span>
      </div>
      ${usbHtml}
    </div>`;
}

function populateNetworkForm(payload) {
  const wanForm = $("wanForm");
  const lanForm = $("lanForm");
  if (!wanForm || !lanForm || !payload) return;
  const wan = payload.wan || {};
  const lan = payload.lan || {};
  const dns = payload.dns || {};
  const usbConfigurable = !(payload.usb_wan && payload.usb_wan.configurable === false);
  const usbSupported = usbConfigurable && Boolean((payload.usb_wan && payload.usb_wan.supported)
    || (payload.features && payload.features.usb_wan_supported));
  const usbOpt = $("wanUsbOption");
  if (usbOpt) {
    usbOpt.disabled = !usbSupported;
    usbOpt.classList.toggle("hidden", !usbSupported);
  }
  const modes = usbSupported ? ["pppoe", "dhcp", "ap", "static", "usb_wan"] : ["pppoe", "dhcp", "ap", "static"];
  $("wanMode").value = modes.includes(wan.mode) ? wan.mode : "dhcp";
  $("wanUsername").value = wan.username || "";
  $("wanPassword").value = "";
  $("wanPassword").placeholder = wan.has_password ? "已保存，留空不修改" : "请输入 PPPoE 密码";
  $("wanPasswordHint").classList.toggle("hidden", !wan.has_password);
  $("wanIp").value = wan.ipaddr || "";
  $("wanNetmask").value = wan.netmask || "";
  $("wanGateway").value = wan.gateway || "";
  $("wanDns").value = Array.isArray(wan.dns) ? wan.dns.join(", ") : "";
  updateWanModeFields();

  $("lanIp").value = lan.ipaddr || "";
  $("lanNetmask").value = lan.netmask || "";
  $("lanDhcpEnabled").value = lan.dhcp_enabled ? "true" : "false";
  $("lanDhcpStart").value = lan.dhcp_start_ip || "";
  $("lanDhcpEnd").value = lan.dhcp_end_ip || "";
  $("lanLeaseTime").value = lan.leasetime || "";
  $("lanDnsServers").value = Array.isArray(dns.servers) ? dns.servers.join(", ") : "";
  $("wanStatus").textContent = "";
  $("lanStatus").textContent = "";
  wanForm.dataset.deviceId = payload.deviceId || state.deviceId || "";
  lanForm.dataset.deviceId = payload.deviceId || state.deviceId || "";
}

async function loadNetwork() {
  const status = $("networkLoadStatus");
  if (isAllMode() || !state.deviceId) {
    state.network = null;
    if (status) status.textContent = "请先选择具体路由器";
    if ($("networkCurrent")) {
      $("networkCurrent").innerHTML = `<div class="empty">总览模式下请先在顶部下拉菜单选择一台具体路由器</div>`;
    }
    return;
  }
  const deviceId = state.deviceId;
  if (status) status.textContent = "读取配置中...";
  try {
    const payload = await api(`/api/network?device_id=${encodeURIComponent(deviceId)}`);
    if (state.deviceId !== deviceId) return;
    payload.deviceId = deviceId;
    state.network = payload;
    renderNetworkSummary(payload);
    populateNetworkForm(payload);
    if (status) status.textContent = `已读取 · ${new Date().toLocaleTimeString()}`;
  } catch (err) {
    if (state.deviceId !== deviceId) return;
    state.network = null;
    if (status) status.textContent = `读取失败：${err.message}`;
    $("networkCurrent").innerHTML = `<div class="empty">${escapeHtml(err.message)}</div>`;
    showAlert(`读取 WAN/LAN 配置失败：${err.message}`);
  }
}

async function saveWanSettings(event) {
  event.preventDefault();
  const btn = $("wanSaveBtn");
  const status = $("wanStatus");
  if (isAllMode() || !state.deviceId) {
    showAlert("请先在顶部下拉菜单选择一台具体路由器");
    return;
  }
  const mode = $("wanMode").value;
  const params = { mode };
  if (mode === "pppoe") {
    const username = $("wanUsername").value.trim();
    const password = $("wanPassword").value;
    if (!username) {
      status.textContent = "请填写 PPPoE 账号";
      showAlert("请填写 PPPoE 账号");
      return;
    }
    params.username = username;
    if (password) params.password = password;
  } else if (mode === "static") {
    params.ipaddr = $("wanIp").value.trim();
    params.netmask = $("wanNetmask").value.trim();
    params.gateway = $("wanGateway").value.trim();
    params.dns_servers = $("wanDns").value.trim();
    if (!params.ipaddr || !params.netmask || !params.gateway) {
      status.textContent = "请填写 WAN IP、子网掩码和默认网关";
      showAlert("请填写 WAN IP、子网掩码和默认网关");
      return;
    }
  }
  const modeLabel = WAN_MODE_LABELS[mode] || mode;
  const confirmText = mode === "usb_wan"
    ? "确认切换到 USB_WAN（usb0，DHCP）？将启用 USB_WAN、加入 WAN 防火墙区域并停用原以太网 WAN，网络会短暂中断。"
    : `确认保存 WAN 设置（${modeLabel}）并重载网络？WAN 连接会短暂中断。`;
  if (!window.confirm(confirmText)) return;
  btn.disabled = true;
  status.textContent = "保存中...";
  try {
    const payload = await api("/api/actions", {
      method: "POST",
      body: JSON.stringify({ device_id: state.deviceId, action: "set_wan", params, confirm: true }),
    });
    const res = payload.result || {};
    await Promise.allSettled([loadAudit(), loadState(), loadDevices()]);
    await loadNetwork();
    const unchanged = res.changed === false;
    status.textContent = unchanged ? "配置未变化" : `已保存：${modeLabel}`;
    showAlert(unchanged ? "WAN 配置未变化" : `WAN 设置已保存（${modeLabel}）`, true);
  } catch (err) {
    status.textContent = `保存失败：${err.message}`;
    showAlert(`保存 WAN 设置失败：${err.message}`);
    try { await loadAudit(); } catch { /* ignore */ }
  } finally {
    btn.disabled = false;
  }
}

async function saveLanSettings(event) {
  event.preventDefault();
  const btn = $("lanSaveBtn");
  const status = $("lanStatus");
  if (isAllMode() || !state.deviceId) {
    showAlert("请先在顶部下拉菜单选择一台具体路由器");
    return;
  }
  const ipaddr = $("lanIp").value.trim();
  const netmask = $("lanNetmask").value.trim();
  if (!ipaddr || !netmask) {
    status.textContent = "请填写 LAN 地址和子网掩码";
    showAlert("请填写 LAN 地址和子网掩码");
    return;
  }
  const params = {
    ipaddr,
    netmask,
    dhcp_enabled: $("lanDhcpEnabled").value === "true",
    leasetime: $("lanLeaseTime").value.trim(),
    dns_servers: $("lanDnsServers").value.trim(),
  };
  const dhcpStart = $("lanDhcpStart").value.trim();
  const dhcpEnd = $("lanDhcpEnd").value.trim();
  if (dhcpStart || dhcpEnd) {
    if (!dhcpStart || !dhcpEnd) {
      status.textContent = "请同时填写 DHCP 起始 IP 和结束 IP";
      showAlert("请同时填写 DHCP 起始 IP 和结束 IP");
      return;
    }
    params.dhcp_start = dhcpStart;
    params.dhcp_end = dhcpEnd;
  }
  const old = (state.network && state.network.lan) || {};
  const ipChanged = String(old.ipaddr || "") !== ipaddr || String(old.netmask || "") !== netmask;
  const confirmText = ipChanged
    ? "确认修改 LAN 地址/子网掩码？路由器会重载网络，当前管理连接可能短暂中断，NAS 会自动把该设备管理地址更新为新 IP。"
    : "确认保存 LAN / DHCP / DNS 设置并重载 dnsmasq？";
  if (!window.confirm(confirmText)) return;
  btn.disabled = true;
  status.textContent = "保存中...";
  try {
    const payload = await api("/api/actions", {
      method: "POST",
      body: JSON.stringify({ device_id: state.deviceId, action: "set_lan", params, confirm: true }),
    });
    const res = payload.result || {};
    await Promise.allSettled([loadAudit(), loadDevices()]);
    if (res.lan_ip_changed) {
      status.textContent = "已保存，等待路由器重载网络...";
      showAlert(res.message || "LAN 配置已保存，管理地址将在网络重载后更新", true);
      setTimeout(async () => {
        try {
          await loadDevices();
          await loadState();
          if (state.tab === "network") await loadNetwork();
          if ($("lanStatus")) $("lanStatus").textContent = "LAN 配置已生效";
        } catch (err) {
          if ($("lanStatus")) $("lanStatus").textContent = `已保存，重连检查失败：${err.message}`;
        }
      }, 8000);
    } else {
      await loadState();
      await loadNetwork();
      const unchanged = res.changed === false;
      status.textContent = unchanged ? "配置未变化" : "已保存";
      showAlert(unchanged ? "LAN 配置未变化" : "LAN / DHCP / DNS 设置已保存", true);
    }
  } catch (err) {
    status.textContent = `保存失败：${err.message}`;
    showAlert(`保存 LAN 设置失败：${err.message}`);
    try { await loadAudit(); } catch { /* ignore */ }
  } finally {
    btn.disabled = false;
  }
}

async function loadEvents() {
  const payload = await api("/api/events?limit=100");
  const events = payload.events || [];
  if (!events.length) {
    $("eventsList").innerHTML = `<div class="empty">暂无事件。首次采集只建立基线，不刷上下线事件。</div>`;
    return;
  }
  $("eventsList").innerHTML = events.map((e) => `
    <div class="event">
      <span class="time">${escapeHtml(e.ts)}</span>
      <span class="level ${escapeHtml(e.level || "info")}">${escapeHtml(e.type || "")}</span>
      <span>${escapeHtml(e.message || "")}</span>
    </div>`).join("");
}

async function loadAudit() {
  const payload = await api("/api/audit?limit=100");
  const rows = payload.audit || [];
  if (!rows.length) {
    $("auditBody").innerHTML = `<tr><td colspan="4" class="empty">暂无写操作记录</td></tr>`;
    return;
  }
  $("auditBody").innerHTML = rows.map((r) => `
    <tr>
      <td>${escapeHtml(r.ts)}</td>
      <td>${escapeHtml(r.action)}</td>
      <td class="${r.status === "success" ? "signal-good" : "signal-bad"}">${escapeHtml(r.status)}</td>
      <td>${escapeHtml(r.error || JSON.stringify(r.params || {}))}</td>
    </tr>`).join("");
}

async function loadBackups() {
  const payload = await api("/api/backups");
  const items = payload.backups || [];
  if (!items.length) {
    $("backupList").innerHTML = `<div class="empty">暂无备份</div>`;
    return;
  }
  $("backupList").innerHTML = items.map((b) => `
    <div class="file-item">
      <span>${escapeHtml(b.name)}</span>
      <span class="muted">${(b.size / 1024).toFixed(1)} KB · ${escapeHtml(b.modified)}</span>
    </div>`).join("");
}

function renderAll() {
  renderDeviceBadge();
  updateMerlinEntry();
  updateWifiBatchVisibility();
  document.body.classList.toggle("all-mode", isAllMode());
  if (isAllMode()) {
    renderAggregate();
    renderAllModePlaceholders();
    renderClients();
    renderMesh();
    return;
  }
  $("aggregatePanel").classList.add("hidden");
  $("detailOverview").classList.remove("hidden");
  renderOverview();
  renderPorts();
  renderClients();
  renderWifi();
  renderMesh();
  if (state.tab === "network" && state.network && state.network.deviceId === state.deviceId) {
    renderNetworkSummary(state.network);
  }
}

async function pollNow(silent = false) {
  const btn = $("pollBtn");
  const allMode = isAllMode();
  btn.disabled = true;
  btn.textContent = allMode ? "全部巡检中..." : "巡检中...";
  try {
    if (allMode) {
      await api("/api/poll-all", { method: "POST", body: "{}" });
    } else {
      await api("/api/poll", {
        method: "POST",
        body: JSON.stringify({ device_id: state.deviceId }),
      });
    }
    await loadState();
    await loadDevices();
    if (!silent) showAlert(allMode ? "全部路由器巡检完成" : "巡检完成", true);
  } catch (err) {
    showAlert(`巡检失败：${err.message}`);
    await loadState();
    await loadDevices();
  } finally {
    btn.disabled = false;
    btn.textContent = isAllMode() ? "全部巡检" : "立即巡检";
  }
}

async function runAction(action, params = {}, confirmText = "") {
  if (confirmText && !window.confirm(confirmText)) return;
  try {
    const payload = await api("/api/actions", {
      method: "POST",
      body: JSON.stringify({ device_id: state.deviceId, action, params, confirm: true }),
    });
    showAlert(`${action} 已执行：${JSON.stringify(payload.result || {})}`, true);
    await Promise.all([loadAudit(), loadBackups(), loadState()]);
    await loadDevices();
  } catch (err) {
    showAlert(`${action} 失败：${err.message}`);
    try { await loadAudit(); } catch { /* ignore */ }
  }
}

async function probeDevice() {
  if (isAllMode()) { showAlert("请先在顶部下拉菜单选择具体路由器"); return; }
  $("probeResult").textContent = "探测中...";
  try {
    const payload = await api(`/api/devices/${encodeURIComponent(state.deviceId)}/probe`, { method: "POST" });
    $("probeResult").textContent = JSON.stringify(payload.probe, null, 2);
  } catch (err) {
    $("probeResult").textContent = `探测失败：${err.message}`;
  }
}

async function connectDevice() {
  if (isAllMode()) { showAlert("请先在顶部下拉菜单选择具体路由器"); return; }
  $("probeResult").textContent = "验证访问令牌...";
  try {
    const payload = await api(`/api/devices/${encodeURIComponent(state.deviceId)}/connect`, { method: "POST" });
    $("probeResult").textContent = JSON.stringify(payload.result || { ok: true }, null, 2);
  } catch (err) {
    $("probeResult").textContent = `验证失败（${err.code || "error"}）：${err.message}`;
  }
}

function switchTab(tab) {
  state.tab = tab;
  document.body.classList.toggle("store-tab", tab === "apps");
  document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
  document.querySelectorAll(".view").forEach((v) => v.classList.toggle("active", v.dataset.view === tab));
  if (tab === "events") loadEvents().catch((e) => showAlert(e.message));
  if (tab === "audit") loadAudit().catch((e) => showAlert(e.message));
  if (tab === "backup") loadBackups().catch((e) => showAlert(e.message));
  if (tab === "access") {
    renderAccessInfo();
    populateAccessForm(false);
    renderUpdateDevices();
    renderTokenDevices();
    loadConfig().catch(() => {});
  }
  if (tab === "wifi") {
    updateWifiBatchVisibility();
  }
  if (tab === "mesh") {
    renderMesh();
  }
  if (tab === "apps") {
    loadPackages().catch((e) => showAlert(e.message));
    renderAppInstallDevices();
  }
  if (tab === "clients") {
    loadReports().catch((e) => showAlert(e.message));
  }
  if (tab === "network") {
    loadNetwork().catch((e) => showAlert(e.message));
  }
}

async function quickAddDevice() {
  const ip = String($("quickIp").value || "").trim();
  const key = String($("quickKey").value || "");
  const status = $("quickStatus");
  const output = $("quickResult");
  if (!ip) {
    showAlert("请填写路由器 IP");
    return;
  }
  if (/[\r\n|]/.test(key)) {
    showAlert("连接密钥不能包含换行或竖线字符");
    return;
  }
  const existingDevice = state.devices.find((d) => String(d.gateway_ip || "") === ip);
  const btn = $("quickAddBtn");
  btn.disabled = true;
  btn.textContent = "添加中...";
  status.textContent = "正在保存新设备...";
  try {
    const payload = await api("/api/devices/batch", {
      method: "POST",
      body: JSON.stringify({
        devices: [{
          name: existingDevice ? (existingDevice.name || `路由器-${ip}`) : `新路由-${ip}`,
          gateway_ip: ip,
          username: "root",
          password: key,
          api_token: "",
        }],
      }),
    });
    const results = payload.results || [];
    const first = results[0] || {};
    const lines = [
      `添加完成：新增 ${payload.added ?? 0} 台，更新 ${payload.updated ?? 0} 台，失败 ${payload.failed ?? 0} 台`,
      first.ok
        ? `[成功] ${first.action === "added" ? "新增" : "更新"}：${first.name || ip} -> ${first.gateway_ip || ip}（${first.id || "-"}）`
        : `[失败] ${first.name || ip}：${first.error || "未知错误"}`,
    ];
    output.textContent = lines.join("\n");
    status.textContent = `新增 ${payload.added ?? 0}，更新 ${payload.updated ?? 0}，失败 ${payload.failed ?? 0}`;
    $("quickKey").value = "";
    state.quickDirty = false;
    await loadDevices();
    const targetId = first.ok ? first.id : null;
    if (targetId) {
      await switchToDevice(targetId);
    } else {
      await loadState();
    }
    let bridgeNote = "";
    if (targetId) {
      const targetDevice = state.devices.find((d) => d.id === targetId);
      if (!targetDevice || !targetDevice.has_token) {
        bridgeNote = "；设备已注册，默认无 Token，请在下方“API Token 下发”点击“一键下发 API Token”";
        status.textContent = "设备已注册，等待下发 API Token";
        output.textContent = lines.concat(["", `Token 状态：${bridgeNote.replace(/^；/, "")}`]).join("\n");
      } else {
        status.textContent = "种子设备已保存，正在 Bridge 菊花链自动注册局域网设备...";
        try {
          const bridgePayload = await discoverBridgeForDevice(targetId, true);
          state.bridgeDiscovered = bridgePayload;
          const bridgeLines = formatBridgePayload(bridgePayload, true);
          output.textContent = lines.concat(["", "Bridge 菊花链自动注册：", ...bridgeLines]).join("\n");
          if ($("bridgeResult")) $("bridgeResult").textContent = bridgeLines.join("\n");
          if ($("bridgeStatus")) {
            $("bridgeStatus").textContent = `发现 ${bridgePayload.discovered ?? 0} 台，新增 ${bridgePayload.added ?? 0}，更新 ${bridgePayload.updated ?? 0}，失败 ${bridgePayload.failed ?? 0}`;
          }
          if ((bridgePayload.discovered ?? 0) > 0) {
            await loadDevices();
            await loadState();
          }
          bridgeNote = `；Bridge 新增 ${bridgePayload.added ?? 0} 台，更新 ${bridgePayload.updated ?? 0} 台`;
        } catch (bridgeErr) {
          const bridgeErrorLine = `Bridge 自动注册未完成：${bridgeErr.message}`;
          output.textContent = lines.concat(["", bridgeErrorLine]).join("\n");
          if ($("bridgeResult")) $("bridgeResult").textContent = bridgeErrorLine;
          if ($("bridgeStatus")) $("bridgeStatus").textContent = "自动注册未完成";
        }
      }
    }
    showAlert(`设备已保存：${first.gateway_ip || ip}${bridgeNote}`, !!first.ok);
  } catch (err) {
    const detail = err.payload && err.payload.results
      ? `\n${err.payload.results.map((r) => `[失败] ${r.name || ""} ${r.gateway_ip || ""}：${r.error || "未知错误"}`).join("\n")}`
      : "";
    output.textContent = `添加失败：${err.message}${detail}`;
    status.textContent = "添加失败";
    showAlert(`添加设备失败：${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "添加新设备";
  }
}

async function discoverBridgeForDevice(deviceId, autoRegister) {
  return api("/api/devices/bridge-discover", {
    method: "POST",
    body: JSON.stringify({ device_id: deviceId, auto_register: !!autoRegister, max_depth: 3 }),
  });
}

function formatBridgePayload(payload, autoRegister) {
  const lines = [];
  const seed = payload.seed || {};
  const peers = payload.peers || [];
  lines.push(`种子：${seed.name || seed.id || "-"} -> ${seed.base_url || "-"}`);
  lines.push(`扫描网段：${(payload.scanned_subnets || []).join("、") || "-"}；发现其他设备 ${payload.discovered ?? peers.length} 台`);
  if (!peers.length) {
    lines.push("未发现其他使用同一 Token 的 WRT 插件设备。");
  }
  peers.forEach((p, idx) => {
    const existingText = p.existing ? `已存在（${p.existing_name || p.existing_id || "-"}）` : "新设备";
    lines.push(`${idx + 1}. ${p.name || p.hostname || "-"} · ${p.gateway_ip || p.lan_ip || "-"} · ${p.model || "WRT"} · ${p.arch || "-"} · 插件 ${p.agent_version || "-"} · ${existingText}`);
  });
  if (autoRegister) {
    const results = payload.results || [];
    lines.push(`自动注册结果：新增 ${payload.added ?? 0} 台，更新 ${payload.updated ?? 0} 台，失败 ${payload.failed ?? 0} 台（共享同一 Token）`);
    results.forEach((r) => {
      lines.push(r.ok
        ? `[${r.action === "added" ? "新增" : "更新"}] ${r.name || r.gateway_ip} -> ${r.gateway_ip || "-"}（${r.id || "-"}）`
        : `[失败] ${r.name || r.gateway_ip || "-"}：${r.error || "未知错误"}`);
    });
  } else if (peers.length) {
    lines.push("点击“全部添加”可把以上设备按共享 Token 注册到 NAS 管理端。");
  }
  if ((payload.errors || []).length) {
    lines.push("部分节点扫描失败：");
    payload.errors.forEach((item) => lines.push(`- ${item}`));
  }
  return lines;
}

async function ensureBridgeSeedDevice() {
  const ip = String($("quickIp").value || "").trim();
  const key = String($("quickKey").value || "");
  if (!ip) {
    throw new Error("请先在上方填写种子路由器 IP");
  }
  if (/[\r\n|]/.test(key)) {
    throw new Error("连接密钥不能包含换行或竖线字符");
  }
  const existing = state.devices.find((d) => String(d.gateway_ip || "") === ip);
  const payload = await api("/api/devices/batch", {
    method: "POST",
    body: JSON.stringify({
      devices: [{
        name: existing ? (existing.name || `路由器-${ip}`) : `路由-${ip}`,
        gateway_ip: ip,
        username: "root",
        password: key,
        api_token: "",
      }],
    }),
  });
  const first = (payload.results || [])[0] || {};
  if (!first.ok) {
    throw new Error(first.error || "保存种子路由器失败");
  }
  await loadDevices();
  return first.id;
}

async function runBridgeAction(autoRegister) {
  const btn = $(autoRegister ? "bridgeAddAllBtn" : "bridgeDiscoverBtn");
  const status = $("bridgeStatus");
  const output = $("bridgeResult");
  if (!btn || !output) return;
  btn.disabled = true;
  const oldText = btn.textContent;
  btn.textContent = autoRegister ? "注册中..." : "扫描中...";
  status.textContent = autoRegister ? "正在菊花链发现并注册局域网设备..." : "正在扫描局域网设备...";
  try {
    const seedId = await ensureBridgeSeedDevice();
    const payload = await discoverBridgeForDevice(seedId, autoRegister);
    state.bridgeDiscovered = payload;
    const lines = formatBridgePayload(payload, autoRegister);
    output.textContent = lines.join("\n");
    status.textContent = autoRegister
      ? `发现 ${payload.discovered ?? 0} 台，新增 ${payload.added ?? 0}，更新 ${payload.updated ?? 0}，失败 ${payload.failed ?? 0}`
      : `发现 ${payload.discovered ?? 0} 台设备`;
    if (autoRegister) {
      await loadDevices();
      await loadState();
      showAlert(`Bridge 完成：发现 ${payload.discovered ?? 0} 台，新增 ${payload.added ?? 0} 台，更新 ${payload.updated ?? 0} 台`, (payload.failed ?? 0) === 0);
    } else {
      showAlert(`Bridge 发现 ${payload.discovered ?? 0} 台设备`, true);
    }
  } catch (err) {
    output.textContent = `Bridge 操作失败：${err.message}`;
    status.textContent = "操作失败";
    showAlert(`Bridge 操作失败：${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = oldText;
  }
}

async function deleteCurrentDevice() {
  if (isAllMode()) {
    showAlert("请先在顶部下拉菜单选择要删除的具体路由器");
    return;
  }
  const d = currentDevice();
  if (!d.id) {
    showAlert("当前没有可删除的设备");
    return;
  }
  const label = d.name || d.id;
  if (!window.confirm(`确认从管理端删除设备“${label}”（${d.gateway_ip || d.base_url || d.id}）？\n仅移除管理端注册记录与本地保存的连接密钥/Token，不会修改路由器配置。`)) {
    return;
  }
  const btn = $("deleteDeviceBtn");
  const status = $("quickStatus");
  const output = $("quickResult");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "删除中...";
  }
  if (status) status.textContent = `正在删除设备 ${label}...`;
  try {
    const payload = await api(`/api/devices/${encodeURIComponent(d.id)}`, { method: "DELETE" });
    if (output) output.textContent = `已删除设备：${payload.name || label}（${payload.deleted || d.id}）`;
    state.deviceId = null;
    state.quickDirty = false;
    await loadDevices();
    await loadState();
    showAlert(`设备已删除：${label}`, true);
  } catch (err) {
    if (output) output.textContent = `删除设备失败：${err.message}`;
    if (status) status.textContent = "删除失败";
    showAlert(`删除设备失败：${err.message}`);
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "删除当前设备";
    }
  }
}

async function quickSaveDevice() {
  if (isAllMode()) {
    showAlert("请先在顶部下拉菜单选择一台具体路由器，再点击保存");
    return;
  }
  const d = currentDevice();
  if (!d.id) {
    showAlert("暂无已配置设备，请先填写 IP 和连接密钥后点击“添加新设备”");
    return;
  }
  const ip = String($("quickIp").value || "").trim() || d.gateway_ip || "";
  const key = String($("quickKey").value || "");
  if (!ip) {
    showAlert("请填写路由器 IP");
    return;
  }
  const btn = $("quickSaveBtn");
  const status = $("quickStatus");
  const output = $("quickResult");
  btn.disabled = true;
  btn.textContent = "保存中...";
  status.textContent = "正在保存当前设备配置...";
  try {
    const payload = await api(`/api/devices/${encodeURIComponent(d.id)}/settings`, {
      method: "POST",
      body: JSON.stringify({
        username: d.username || "root",
        gateway_ip: ip,
        password: key,
        api_token: "",
      }),
    });
    const poll = payload.poll || null;
    const lines = [
      `已保存设备：${(payload.device && payload.device.name) || d.name || d.id}`,
      `IP：${(payload.device && payload.device.gateway_ip) || ip}`,
      poll ? `巡检：${poll.ok === false ? `失败 - ${poll.error || "未知错误"}` : "成功"}` : "巡检：未执行",
    ];
    output.textContent = lines.join("\n");
    $("quickKey").value = "";
    state.quickDirty = false;
    await loadDevices();
    populateAccessForm(true);
    await loadState();
    status.textContent = poll && poll.ok === false ? "已保存，但巡检失败" : "已保存并巡检";
    showAlert(poll && poll.ok === false ? `配置已保存，但巡检失败：${poll.error || "未知错误"}` : "当前设备配置已保存并生效", !(poll && poll.ok === false));
  } catch (err) {
    output.textContent = `保存失败：${err.message}`;
    status.textContent = "保存失败";
    showAlert(`保存设备配置失败：${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "保存";
  }
}

async function quickTestDevices() {
  const ip = String($("quickIp").value || "").trim();
  const key = String($("quickKey").value || "");
  const btn = $("quickTestBtn");
  const output = $("quickResult");
  const status = $("quickStatus");
  btn.disabled = true;
  btn.textContent = "测试中...";
  status.textContent = "正在批量测试已配置设备与表单 IP...";
  output.textContent = "正在测试，请稍候...";
  try {
    const payload = await api("/api/devices/batch-test", {
      method: "POST",
      body: JSON.stringify({ gateway_ip: ip, connection_key: key }),
    });
    const results = payload.results || [];
    const lines = [`批量测试完成：成功 ${payload.success ?? 0} 台，失败 ${payload.failed ?? 0} 台`, ""];
    for (const r of results) {
      if (r.ok) {
        const parts = [`[成功] ${r.name}（${r.gateway_ip}）`, `插件 ${r.service || "-"} ${r.version || ""}`.trim()];
        if (r.token_ok === true) parts.push("Token 验证通过");
        else if (r.token_ok === false) parts.push(`Token 验证失败：${r.auth_error || "未知错误"}`);
        else parts.push("未执行 Token 验证");
        lines.push(parts.join(" · "));
      } else {
        lines.push(`[失败] ${r.name}（${r.gateway_ip}）：${r.error || "未知错误"}`);
      }
    }
    output.textContent = lines.join("\n");
    status.textContent = `成功 ${payload.success ?? 0} 台，失败 ${payload.failed ?? 0} 台`;
    showAlert(`批量测试完成：成功 ${payload.success ?? 0} 台，失败 ${payload.failed ?? 0} 台`, (payload.failed ?? 0) === 0);
  } catch (err) {
    output.textContent = `批量测试失败：${err.message}`;
    status.textContent = "批量测试失败";
    showAlert(`批量测试失败：${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "批量测试";
  }
}

async function saveUpdateRepo() {
  const input = $("updateRepoInput");
  const repo = String(input.value || "").trim();
  const status = $("repoStatus");
  if (!repo) {
    showAlert("请填写更新源仓库，例如 TZYLXS/opmanager");
    return;
  }
  const btn = $("saveRepoBtn");
  btn.disabled = true;
  btn.textContent = "保存中...";
  status.textContent = "正在保存更新源...";
  try {
    const payload = await api("/api/settings/update-repo", {
      method: "POST",
      body: JSON.stringify({ repo }),
    });
    state.repoDirty = false;
    input.value = payload.repo || repo;
    status.textContent = `已保存更新源：${payload.repo || repo}`;
    showAlert(`更新源已保存：${payload.repo || repo}`, true);
    await loadConfig();
  } catch (err) {
    status.textContent = "保存失败";
    showAlert(`保存更新源失败：${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "保存更新源";
  }
}

function formatUpdateResults(payload, label) {
  const results = payload.results || [];
  const lines = [`${label}完成：成功 ${payload.success ?? 0} 台，失败 ${payload.failed ?? 0} 台`, ""];
  for (const r of results) {
    if (r.ok) {
      const res = r.result || {};
      lines.push(`[成功] ${r.name || r.device_id}（${r.device_id}）：${res.package || "-"} · 版本 ${res.agent_version || res.package_version || "-"} · 验证 ${res.verified ? "通过" : "未验证"}`);
      if (r.log) lines.push(r.log);
    } else {
      lines.push(`[失败] ${r.name || r.device_id}（${r.device_id}）：${r.error || "未知错误"}`);
      if (r.output) lines.push(r.output);
    }
    lines.push("");
  }
  return lines.join("\n");
}

async function updatePlugins() {
  const deviceIds = getCheckedIds("updateDevices");
  if (!deviceIds.length) {
    showAlert("请至少勾选一台路由器");
    return;
  }
  const repo = String($("updateRepoInput").value || "").trim();
  const btn = $("updatePluginsBtn");
  const output = $("updateResult");
  const status = $("updateStatus");
  btn.disabled = true;
  btn.textContent = "更新中...";
  status.textContent = `共 ${deviceIds.length} 台，正在从更新源下载并安装...`;
  output.textContent = `正在从更新源${repo ? `（${repo}）` : ""}获取最新插件包并依次更新 ${deviceIds.length} 台路由器，请稍候...`;
  try {
    const payload = await api("/api/devices/update-plugin-batch", {
      method: "POST",
      body: JSON.stringify({ device_ids: deviceIds, repo }),
    });
    output.textContent = formatUpdateResults(payload, "一键更新");
    status.textContent = `成功 ${payload.success ?? 0} 台，失败 ${payload.failed ?? 0} 台`;
    await loadDevices();
    await loadState();
    showAlert(`一键更新完成：成功 ${payload.success ?? 0} 台，失败 ${payload.failed ?? 0} 台`, (payload.failed ?? 0) === 0);
  } catch (err) {
    const detail = err.payload && err.payload.results ? `\n\n${formatUpdateResults(err.payload, "一键更新")}` : "";
    output.textContent = `一键更新失败：${err.message}${detail}`;
    status.textContent = "一键更新失败";
    showAlert(`一键更新失败：${err.message}`);
    await loadState().catch(() => {});
  } finally {
    btn.disabled = false;
    btn.textContent = "一键更新选中设备";
  }
}

async function issueTokens() {
  const deviceIds = getCheckedIds("tokenDevices");
  if (!deviceIds.length) {
    showAlert("请至少勾选一台已注册路由器");
    return;
  }
  const rotate = !!$("tokenRotate").checked;
  const btn = $("issueTokenBtn");
  const status = $("tokenStatus");
  const output = $("tokenResult");
  btn.disabled = true;
  btn.textContent = "下发中...";
  status.textContent = `共 ${deviceIds.length} 台，正在通过 SSH 写入 Token...`;
  output.textContent = "正在下发 API Token，请稍候...";
  try {
    const payload = await api("/api/devices/issue-token", {
      method: "POST",
      body: JSON.stringify({ device_ids: deviceIds, rotate }),
    });
    const lines = [`Token 下发完成：成功 ${payload.success ?? 0} 台，失败 ${payload.failed ?? 0} 台`, ""];
    for (const r of payload.results || []) {
      if (r.ok) {
        lines.push(`[成功] ${r.name || r.device_id}（${r.device_id}）：${r.token_masked || "******"} · ${r.rotated ? "新 Token" : "复用/下发已有 Token"} · 验证通过`);
      } else {
        lines.push(`[失败] ${r.name || r.device_id}（${r.device_id}）：${r.error || "未知错误"}`);
        if (r.output) lines.push(String(r.output).trim());
      }
      lines.push("");
    }
    output.textContent = lines.join("\n");
    status.textContent = `成功 ${payload.success ?? 0} 台，失败 ${payload.failed ?? 0} 台`;
    await loadDevices();
    await loadState().catch(() => {});
    showAlert(`API Token 下发完成：成功 ${payload.success ?? 0} 台，失败 ${payload.failed ?? 0} 台`, (payload.failed ?? 0) === 0);
  } catch (err) {
    output.textContent = `API Token 下发失败：${err.message}`;
    status.textContent = "下发失败";
    showAlert(`API Token 下发失败：${err.message}`);
    await loadState().catch(() => {});
  } finally {
    btn.disabled = false;
    btn.textContent = "一键下发 API Token";
  }
}

function collectWifiBatchProfile(band, prefix) {
  const enableEl = $(`wifiBatch${prefix}Enable`);
  if (!enableEl || !enableEl.checked) return null;
  const ssid = String($(`wifiBatch${prefix}Ssid`).value || "").trim();
  const encryption = String($(`wifiBatch${prefix}Enc`).value || "psk2");
  const key = String($(`wifiBatch${prefix}Key`).value || "");
  if (!ssid) throw new Error(`${band} Wi-Fi 名称不能为空`);
  if (new TextEncoder().encode(ssid).length > 32) throw new Error(`${band} Wi-Fi 名称不能超过 32 字节`);
  if (encryption !== "none" && (key.length < 8 || key.length > 63)) {
    throw new Error(`${band} Wi-Fi 密码长度必须在 8-63 个字符之间`);
  }
  return { band, ssid, encryption, key: encryption === "none" ? "" : key };
}

function collectWifiWizardProfile(band, ssid, encryption, key) {
  ssid = String(ssid || "").trim();
  encryption = String(encryption || "psk2");
  key = String(key || "");
  if (!ssid) throw new Error(`${band} Wi-Fi 名称不能为空`);
  if (new TextEncoder().encode(ssid).length > 32) throw new Error(`${band} Wi-Fi 名称不能超过 32 字节`);
  if (encryption !== "none" && (key.length < 8 || key.length > 63)) {
    throw new Error(`${band} Wi-Fi 密码长度必须在 8-63 个字符之间`);
  }
  return { band, ssid, encryption, key: encryption === "none" ? "" : key };
}

function collectWifiBatchRequest() {
  const smart = !!($("wifiBatchSmartConnect") && $("wifiBatchSmartConnect").checked);
  if (smart) {
    const profile = collectWifiWizardProfile(
      "双频合一",
      $("wifiBatchUnifiedSsid")?.value,
      $("wifiBatchUnifiedEnc")?.value,
      $("wifiBatchUnifiedKey")?.value
    );
    profile.band = "both";
    return { smart_connect: true, profiles: [profile] };
  }
  const profiles = [
    collectWifiBatchProfile("2.4G", "24"),
    collectWifiBatchProfile("5G", "5"),
  ].filter(Boolean);
  if (!profiles.length) throw new Error("请至少勾选并填写 2.4G 或 5G 一组 Wi-Fi 配置");
  return { smart_connect: false, profiles };
}

async function wifiBatchPush() {
  const deviceIds = getCheckedIds("wifiBatchDevices");
  if (!deviceIds.length) {
    showAlert("请至少勾选一台路由器");
    return;
  }
  let request;
  try {
    request = collectWifiBatchRequest();
  } catch (err) {
    showAlert(err.message);
    return;
  }
  const { profiles, smart_connect } = request;
  const btn = $("wifiBatchBtn");
  const status = $("wifiBatchStatus");
  const output = $("wifiBatchResult");
  btn.disabled = true;
  btn.textContent = "下发中...";
  status.textContent = `共 ${deviceIds.length} 台，正在下发 ${smart_connect ? "双频合一（2.4G / 5G）" : profiles.map((p) => p.band).join(" / ")} Wi-Fi 配置...`;
  output.textContent = "正在写入路由器无线配置并重载 Wi-Fi，请稍候...";
  try {
    const payload = await api("/api/devices/wifi-batch", {
      method: "POST",
      body: JSON.stringify({ device_ids: deviceIds, smart_connect, profiles }),
    });
    const lines = [`Wi-Fi 批量下发完成：成功 ${payload.success ?? 0} 台，失败 ${payload.failed ?? 0} 台`, ""];
    for (const r of payload.results || []) {
      lines.push(`${r.ok ? "[成功]" : "[失败]"} ${r.name || r.device_id}（${r.device_id}）${r.error ? "：" + r.error : ""}`);
      for (const b of r.bands || []) {
        const detail = b.ok
          ? `名称 ${b.ssid} · 加密 ${b.encryption}`
          : `名称 ${b.ssid} · 加密 ${b.encryption} · ${b.error || "失败"}`;
        lines.push(`  - ${b.band}：${detail}`);
      }
      lines.push("");
    }
    output.textContent = lines.join("\n");
    status.textContent = `成功 ${payload.success ?? 0} 台，失败 ${payload.failed ?? 0} 台`;
    await loadDevices();
    await loadState().catch(() => {});
    showAlert(`Wi-Fi 批量下发完成：成功 ${payload.success ?? 0} 台，失败 ${payload.failed ?? 0} 台`, (payload.failed ?? 0) === 0);
  } catch (err) {
    output.textContent = `Wi-Fi 批量下发失败：${err.message}`;
    status.textContent = "下发失败";
    showAlert(`Wi-Fi 批量下发失败：${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "一键批量下发 Wi-Fi";
  }
}

async function bindClient(btn) {
  if (isAllMode()) {
    showAlert("请先在顶部下拉菜单选择一台具体路由器");
    return;
  }
  const mac = btn.dataset.bindMac || "";
  const ip = btn.dataset.bindIp || "";
  const bound = btn.dataset.bound === "1";
  if (!mac) return;
  if (bound) {
    btn.disabled = true;
    try {
      await api("/api/actions", {
        method: "POST",
        body: JSON.stringify({
          device_id: state.deviceId,
          action: "unbind_client",
          params: { mac },
          confirm: true,
        }),
      });
      showAlert(`已解绑 ${mac} 的静态 IP 绑定`, true);
      await loadState();
      await loadAudit().catch(() => {});
    } catch (err) {
      showAlert(`解绑失败：${err.message}`);
    } finally {
      btn.disabled = false;
    }
    return;
  }
  if (!ip) {
    showAlert("该终端没有 IP，无法绑定");
    return;
  }
  btn.disabled = true;
  try {
    await api("/api/actions", {
      method: "POST",
      body: JSON.stringify({
        device_id: state.deviceId,
        action: "bind_client",
        params: { mac, ip },
        confirm: true,
      }),
    });
    showAlert(`已绑定：${mac} -> ${ip}，已同步写入路由器静态 DHCP`, true);
    await loadState();
    await loadAudit().catch(() => {});
  } catch (err) {
    showAlert(`绑定失败：${err.message}`);
  } finally {
    btn.disabled = false;
  }
}

function drawQr(container, text) {
  container.innerHTML = "";
  const lib = window.QRCodeLib;
  if (!lib) {
    container.innerHTML = `<div class="muted">二维码库未加载，请复制下方链接查看。</div>`;
    return;
  }
  try {
    const qr = new lib.QRCode(-1, lib.QRErrorCorrectLevel.M);
    qr.addData(text);
    qr.make();
    const count = qr.getModuleCount();
    const cell = Math.max(3, Math.floor(240 / count));
    const margin = 16;
    const size = count * cell + margin * 2;
    const canvas = document.createElement("canvas");
    canvas.width = size;
    canvas.height = size;
    canvas.className = "qr-canvas";
    const ctx = canvas.getContext("2d");
    ctx.fillStyle = "#ffffff";
    ctx.fillRect(0, 0, size, size);
    ctx.fillStyle = "#000000";
    for (let row = 0; row < count; row += 1) {
      for (let col = 0; col < count; col += 1) {
        if (qr.isDark(row, col)) {
          ctx.fillRect(margin + col * cell, margin + row * cell, cell, cell);
        }
      }
    }
    container.appendChild(canvas);
  } catch (err) {
    container.innerHTML = `<div class="muted">二维码生成失败：${escapeHtml(err.message)}</div>`;
  }
}

function showReport(meta) {
  const box = $("reportBox");
  if (!box || !meta) return;
  const url = meta.url || "";
  box.innerHTML = `
    <div class="report-card">
      <div id="reportQr" class="qr-box"></div>
      <div class="report-meta">
        <div><strong>${escapeHtml(meta.device_name || meta.device_id || "-")} · 每周流量报告</strong></div>
        <div class="muted">统计周起始 ${escapeHtml(meta.week_start || "-")} · 终端 ${escapeHtml(meta.client_count ?? "-")} 台 · 总流量 ${formatBytes(meta.total_bytes)}</div>
        <div class="muted">生成 ${escapeHtml(meta.created_at || "-")} · 有效期至 ${escapeHtml(meta.expires_at || "-")}（48 小时后自动清理）</div>
        <div class="report-links">
          <a class="link-btn" href="${escapeHtml(url)}" target="_blank" rel="noopener">打开报告</a>
          <button type="button" class="btn small" id="copyReportUrlBtn">复制链接</button>
        </div>
        <div class="muted report-url">${escapeHtml(url)}</div>
      </div>
    </div>`;
  drawQr($("reportQr"), url);
  const copyBtn = $("copyReportUrlBtn");
  if (copyBtn) {
    copyBtn.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(url);
        showAlert("报告链接已复制", true);
      } catch {
        showAlert(`复制失败，请手动复制：${url}`);
      }
    });
  }
}

function renderReportList() {
  const list = $("reportList");
  if (!list) return;
  const items = state.reports || [];
  if (!items.length) {
    list.innerHTML = `<div class="muted">暂无有效报告（已生成报告保存 48 小时后自动清理）。</div>`;
    return;
  }
  list.innerHTML = items.map((r) => `
    <div class="file-item report-item">
      <span><strong>${escapeHtml(r.device_name || r.device_id || "-")}</strong> · 周起始 ${escapeHtml(r.week_start || "-")} · 终端 ${escapeHtml(r.client_count ?? "-")} · ${formatBytes(r.total_bytes)}</span>
      <span class="muted">${escapeHtml(r.created_at || "-")} · 至 ${escapeHtml(r.expires_at || "-")} · <a class="link-btn" href="${escapeHtml(r.url || "#")}" target="_blank" rel="noopener">查看</a></span>
    </div>`).join("");
}

async function loadReports() {
  try {
    const payload = await api("/api/reports");
    state.reports = payload.reports || [];
    renderReportList();
  } catch (err) {
    const list = $("reportList");
    if (list) list.innerHTML = `<div class="muted signal-bad">读取报告列表失败：${escapeHtml(err.message)}</div>`;
  }
}

async function generateWeeklyReport() {
  if (isAllMode() || !state.deviceId) {
    showAlert("请先在顶部下拉菜单选择一台具体路由器");
    return;
  }
  const btn = $("generateReportBtn");
  btn.disabled = true;
  btn.textContent = "生成中...";
  try {
    const payload = await api("/api/reports/weekly", {
      method: "POST",
      body: JSON.stringify({ device_id: state.deviceId }),
    });
    showReport(payload.report);
    await loadReports();
    showAlert("每周流量报告已生成，48 小时内可扫码查看", true);
  } catch (err) {
    showAlert(`生成每周流量报告失败：${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "生成每周流量报告";
  }
}

function renderPackages() {
  const tbody = $("packagesBody");
  const summary = $("packageSummary");
  if (!tbody) return;
  const keyword = String(($("packageSearch") && $("packageSearch").value) || "").trim().toLowerCase();
  const deviceNames = new Map((state.devices || []).map((d) => [String(d.id || ""), d.name || d.id || ""]));
  const all = (state.packages || []).map((p) => {
    const did = String(p.device_id || (isAllMode() ? "" : state.deviceId) || "");
    return {
      ...p,
      device_id: did,
      device_name: p.device_name || deviceNames.get(did) || did || "-",
    };
  });
  const archSel = $("packageArchFilter");
  if (archSel) {
    const arches = Array.from(new Set(all.map((p) => String(p.arch || "").trim()).filter(Boolean))).sort();
    if (state.packageArch && !arches.includes(state.packageArch)) state.packageArch = "";
    archSel.innerHTML = [
      `<option value="">全部架构</option>`,
      ...arches.map((a) => `<option value="${escapeHtml(a)}"${a === state.packageArch ? " selected" : ""}>${escapeHtml(a)}</option>`),
    ].join("");
    archSel.value = state.packageArch;
  }
  const archFilter = String(state.packageArch || "");
  const filtered = all.filter((p) => {
    if (archFilter && String(p.arch || "") !== archFilter) return false;
    if (!keyword) return true;
    return `${p.name || ""} ${p.version || ""} ${p.arch || ""} ${p.description || ""} ${p.device_name || ""}`.toLowerCase().includes(keyword);
  });
  if (summary) {
    const errors = state.packageErrors || [];
    const scopeText = isAllMode() || state.deviceId === "__all__"
      ? `全部设备（${state.packageDevices.length || state.devices.length || 1} 台）`
      : "";
    const errorText = errors.length
      ? ` · 读取失败：${errors.map((e) => `${e.device_name || e.device_id || "未知设备"}${e.error ? `（${e.error}）` : ""}`).join("、")}`
      : "";
    summary.textContent = `${scopeText ? `${scopeText} · ` : ""}已安装 ${all.length} 个应用${archFilter ? ` · 架构 ${archFilter}` : ""} · 包管理器 ${state.packageManager || "-"}${keyword ? ` · 匹配 ${filtered.length} 个` : ""}${errorText}`;
  }
  if (!all.length) {
    const errors = state.packageErrors || [];
    const msg = errors.length
      ? `未能读取到已安装应用：${errors.map((e) => `${e.device_name || e.device_id || "未知设备"}：${e.error || "读取失败"}`).join("；")}`
      : "设备未返回已安装应用列表";
    tbody.innerHTML = `<tr><td colspan="6" class="empty">${escapeHtml(msg)}</td></tr>`;
    return;
  }
  if (!filtered.length) {
    const cond = [archFilter ? `架构 ${archFilter}` : "", keyword ? `关键词 ${keyword}` : ""].filter(Boolean).join("，");
    tbody.innerHTML = `<tr><td colspan="6" class="empty">没有匹配（${escapeHtml(cond)}）的应用</td></tr>`;
    return;
  }
  tbody.innerHTML = filtered.map((p) => `
    <tr>
      <td>${escapeHtml(p.device_name || "-")}</td>
      <td><strong>${escapeHtml(p.name)}</strong></td>
      <td>${escapeHtml(p.version || "-")}</td>
      <td>${escapeHtml(p.arch || "-")}</td>
      <td>${escapeHtml(p.description || "-")}</td>
      <td><button class="btn danger small" type="button" data-package-remove
        data-device-id="${escapeHtml(p.device_id || "")}"
        data-device-name="${escapeHtml(p.device_name || "")}"
        data-package-name="${escapeHtml(p.name || "")}">删除</button></td>
    </tr>`).join("");
}

async function removePackage(deviceId, name, deviceName, btn) {
  if (!deviceId || !name) {
    showAlert("缺少设备或应用名称");
    return;
  }
  const label = deviceName ? `“${deviceName}”上的` : "";
  if (!window.confirm(`确认删除${label}应用“${name}”？将从路由器卸载该软件包。`)) return;
  if (btn) {
    btn.disabled = true;
    btn.textContent = "删除中...";
  }
  showAlert(`正在删除应用 ${name}...`);
  try {
    await api("/api/packages/uninstall", {
      method: "POST",
      body: JSON.stringify({ device_id: deviceId, name }),
    });
    showAlert(`已删除应用 ${name}`, true);
    await loadPackages();
  } catch (err) {
    showAlert(`删除应用失败：${err.message}`);
    if (btn) {
      btn.disabled = false;
      btn.textContent = "删除";
    }
  }
}

async function loadPackages() {
  const tbody = $("packagesBody");
  const summary = $("packageSummary");
  const useStore = !!(window.OpmStore && typeof window.OpmStore.setLivePackages === "function");
  if (!tbody && !useStore) return;
  const allScope = isAllMode() || !state.deviceId || state.deviceId === "__all__";
  if (tbody) {
    tbody.innerHTML = `<tr><td colspan="6" class="empty">${allScope ? "正在读取全部设备的应用列表..." : "正在读取路由器应用列表..."}</td></tr>`;
  }
  if (summary) summary.textContent = "加载中...";
  if (useStore && typeof window.OpmStore.setLoading === "function") window.OpmStore.setLoading(true);
  try {
    const payload = await api(allScope
      ? "/api/packages?scope=all"
      : `/api/packages?device_id=${encodeURIComponent(state.deviceId)}`);
    state.packages = Array.isArray(payload.packages) ? payload.packages : [];
    state.packageManager = payload.manager || "";
    state.packageDevices = Array.isArray(payload.devices) ? payload.devices : [];
    state.packageErrors = Array.isArray(payload.device_errors) ? payload.device_errors : [];
    if (useStore) {
      window.OpmStore.setLivePackages(payload);
    } else {
      renderPackages();
    }
  } catch (err) {
    state.packages = [];
    state.packageManager = "";
    state.packageDevices = [];
    state.packageErrors = [];
    if (useStore) {
      window.OpmStore.setLiveError(err.message);
    } else {
      if (tbody) tbody.innerHTML = `<tr><td colspan="6" class="empty signal-bad">读取应用列表失败：${escapeHtml(err.message)}</td></tr>`;
      if (summary) summary.textContent = "读取失败";
    }
  }
}

function readFileBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const result = String(reader.result || "");
      const idx = result.indexOf(",");
      resolve(idx >= 0 ? result.slice(idx + 1) : result);
    };
    reader.onerror = () => reject(reader.error || new Error("读取文件失败"));
    reader.readAsDataURL(file);
  });
}

async function installPackageBatch() {
  const box = $("appInstallDevices");
  const deviceIds = getCheckedIds("appInstallDevices");
  const fileInput = $("packageFile");
  const file = fileInput && fileInput.files ? fileInput.files[0] : null;
  const btn = $("installPackageBtn");
  const status = $("packageInstallStatus");
  const output = $("packageInstallResult");
  if (!deviceIds.length) {
    showAlert("请至少勾选一台路由器");
    return;
  }
  if (!file) {
    showAlert("请先选择 .ipk / .apk / .opk 安装包");
    return;
  }
  const ext = (file.name.match(/\.[^.]+$/) || [""])[0].toLowerCase();
  if (![".ipk", ".apk", ".opk"].includes(ext)) {
    showAlert("仅支持 .ipk / .apk / .opk 安装包");
    return;
  }
  if (file.size > 32 * 1024 * 1024) {
    showAlert("安装包不能超过 32MB");
    return;
  }
  btn.disabled = true;
  btn.textContent = "下发中...";
  status.textContent = "正在读取安装包...";
  output.textContent = "正在读取安装包...";
  try {
    const contentBase64 = await readFileBase64(file);
    status.textContent = `正在下发 ${file.name}（${formatBytes(file.size)}）到 ${deviceIds.length} 台路由器...`;
    output.textContent = `正在向 ${deviceIds.length} 台路由器下发 ${file.name}，请稍候...`;
    const payload = await api("/api/packages/install-batch", {
      method: "POST",
      body: JSON.stringify({
        device_ids: deviceIds,
        filename: file.name,
        content_base64: contentBase64,
      }),
    });
    const results = payload.results || [];
    const lines = [
      `批量下发完成：成功 ${payload.success ?? 0} 台，失败 ${payload.failed ?? 0} 台`,
      `安装包：${payload.filename || file.name}（${formatBytes(payload.size ?? file.size)}，sha256 ${payload.sha256 || "-"}）`,
      "",
    ];
    for (const r of results) {
      if (r.ok) {
        const res = r.result || {};
        lines.push(`[成功] ${r.name || r.device_id}（${r.device_id}）：${res.manager || res.package_manager || "-"} 安装成功 · sha256 ${res.sha256 || "-"}`);
        if (res.output) lines.push(String(res.output));
      } else {
        lines.push(`[失败] ${r.name || r.device_id}（${r.device_id}）：${r.error || "未知错误"}`);
        if (r.output) lines.push(String(r.output));
      }
      lines.push("");
    }
    output.textContent = lines.join("\n");
    status.textContent = `成功 ${payload.success ?? 0} 台，失败 ${payload.failed ?? 0} 台`;
    showAlert(`批量下发完成：成功 ${payload.success ?? 0} 台，失败 ${payload.failed ?? 0} 台`, (payload.failed ?? 0) === 0);
    fileInput.value = "";
    if (!isAllMode() && deviceIds.includes(state.deviceId)) {
      loadPackages().catch(() => {});
    }
  } catch (err) {
    output.textContent = `批量下发失败：${err.message}`;
    status.textContent = "批量下发失败";
    showAlert(`批量下发失败：${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "批量下发安装";
  }
}

async function switchToDevice(deviceId) {
  state.deviceId = deviceId;
  state.quickDirty = false;
  const select = $("deviceSelect");
  if (select) select.value = deviceId;
  await loadState();
  await loadDevices();
  populateAccessForm(true);
  renderAccessInfo();
  if (state.tab === "apps") loadPackages().catch(() => {});
  if (state.tab === "network") loadNetwork().catch(() => {});
}

function startAutoRefresh() {
  clearInterval(state.timer);
  state.timer = setInterval(async () => {
    if (document.visibilityState !== "visible") return;
    try {
      await loadState();
      await loadDevices();
    } catch { /* ignore */ }
  }, 5000);
}

document.addEventListener("DOMContentLoaded", async () => {
  loadBrandVersion();
  $("authForm")?.addEventListener("submit", handleAuthSubmit);
  $("logoutBtn")?.addEventListener("click", () => logoutAdmin());
  $("changePasswordBtn")?.addEventListener("click", () => {
    $("passwordError").className = "alert hidden";
    $("passwordError").textContent = "";
    $("passwordForm").reset();
    if (typeof $("passwordDialog").showModal === "function") {
      $("passwordDialog").showModal();
    }
    $("currentPassword")?.focus();
  });
  $("cancelPasswordBtn")?.addEventListener("click", () => $("passwordDialog").close());
  $("passwordForm")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const errorBox = $("passwordError");
    errorBox.className = "alert hidden";
    errorBox.textContent = "";
    const current = $("currentPassword").value;
    const next = $("newPassword").value;
    const confirm = $("confirmNewPassword").value;
    if (next.length < 8) {
      errorBox.textContent = "新密码长度至少 8 位";
      errorBox.className = "alert";
      return;
    }
    if (next !== confirm) {
      errorBox.textContent = "两次输入的新密码不一致";
      errorBox.className = "alert";
      return;
    }
    const btn = $("savePasswordBtn");
    btn.disabled = true;
    try {
      await api("/api/auth/password", {
        method: "POST",
        body: JSON.stringify({
          current_password: current,
          new_password: next,
          new_password_confirm: confirm,
        }),
      });
      $("passwordDialog").close();
      $("passwordForm").reset();
      showAlert("管理员密码已更新，其他登录会话已失效", true);
    } catch (err) {
      errorBox.textContent = err.message || "修改密码失败";
      errorBox.className = "alert";
    } finally {
      btn.disabled = false;
    }
  });

  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });
  $("deviceSelect").addEventListener("change", async (e) => {
    await switchToDevice(e.target.value);
  });
  $("aggregateBody").addEventListener("click", async (e) => {
    const btn = e.target.closest("button[data-device-id]");
    if (!btn) return;
    await switchToDevice(btn.dataset.deviceId);
  });
  $("meshView").addEventListener("click", async (e) => {
    const btn = e.target.closest("button[data-mesh-device-id]");
    if (!btn) return;
    await switchToDevice(btn.dataset.meshDeviceId);
  });
  $("pollBtn").addEventListener("click", () => pollNow(false));
  $("refreshEvents").addEventListener("click", () => loadEvents().catch((e) => showAlert(e.message)));
  $("refreshAudit").addEventListener("click", () => loadAudit().catch((e) => showAlert(e.message)));
  $("backupBtn").addEventListener("click", () => runAction("backup"));
  $("rebootBtn").addEventListener("click", () => runAction("reboot", {}, "确认重启路由器？设备会断开网络约 1 分钟后恢复。"));
  $("probeBtn").addEventListener("click", probeDevice);
  $("connectBtn").addEventListener("click", connectDevice);

  $("quickDeviceForm").addEventListener("input", () => { state.quickDirty = true; });
  $("quickDeviceForm").addEventListener("submit", (e) => e.preventDefault());
  $("quickAddBtn").addEventListener("click", quickAddDevice);
  $("quickSaveBtn").addEventListener("click", quickSaveDevice);
  $("deleteDeviceBtn").addEventListener("click", deleteCurrentDevice);
  $("quickTestBtn").addEventListener("click", quickTestDevices);
  $("bridgeDiscoverBtn").addEventListener("click", () => runBridgeAction(false));
  $("bridgeAddAllBtn").addEventListener("click", () => runBridgeAction(true));

  $("updateRepoInput").addEventListener("input", () => { state.repoDirty = true; });
  $("saveRepoBtn").addEventListener("click", saveUpdateRepo);
  $("updatePluginsBtn").addEventListener("click", updatePlugins);
  $("updateSelectAll").addEventListener("change", (e) => {
    const box = $("updateDevices");
    if (!box) return;
    box.querySelectorAll("input[type=checkbox]").forEach((el) => { el.checked = e.target.checked; });
    syncCheckAll("updateDevices", "updateSelectAll", "updateSelectedCount");
  });
  $("updateDevices").addEventListener("change", () => syncCheckAll("updateDevices", "updateSelectAll", "updateSelectedCount"));

  $("issueTokenBtn").addEventListener("click", issueTokens);
  $("tokenSelectAll").addEventListener("change", (e) => {
    const box = $("tokenDevices");
    if (!box) return;
    box.querySelectorAll("input[type=checkbox]").forEach((el) => { el.checked = e.target.checked; });
    syncCheckAll("tokenDevices", "tokenSelectAll", "tokenSelectedCount");
  });
  $("tokenDevices").addEventListener("change", () => syncCheckAll("tokenDevices", "tokenSelectAll", "tokenSelectedCount"));

  $("wifiBatchBtn").addEventListener("click", wifiBatchPush);
  $("wifiBatchAll").addEventListener("change", (e) => {
    const box = $("wifiBatchDevices");
    if (!box) return;
    box.querySelectorAll("input[type=checkbox]").forEach((el) => { el.checked = e.target.checked; });
    syncCheckAll("wifiBatchDevices", "wifiBatchAll", "wifiBatchSelectedCount");
  });
  $("wifiBatchDevices").addEventListener("change", () => syncCheckAll("wifiBatchDevices", "wifiBatchAll", "wifiBatchSelectedCount"));

  $("appInstallAll").addEventListener("change", (e) => {
    const box = $("appInstallDevices");
    if (!box) return;
    box.querySelectorAll("input[type=checkbox]").forEach((el) => { el.checked = e.target.checked; });
    syncCheckAll("appInstallDevices", "appInstallAll", null);
  });
  $("appInstallDevices").addEventListener("change", () => syncCheckAll("appInstallDevices", "appInstallAll", null));

  $("clientsBody").addEventListener("click", (e) => {
    const gotoBtn = e.target.closest("button[data-goto-device]");
    if (gotoBtn) {
      switchToDevice(gotoBtn.dataset.gotoDevice).catch((err) => showAlert(err.message));
      return;
    }
    const btn = e.target.closest("button.bind-btn");
    if (!btn) return;
    bindClient(btn);
  });
  $("generateReportBtn").addEventListener("click", generateWeeklyReport);
  $("refreshReportsBtn").addEventListener("click", () => loadReports().catch((e) => showAlert(e.message)));

  $("refreshPackagesBtn")?.addEventListener("click", () => loadPackages().catch((e) => showAlert(e.message)));
  $("packageSearch")?.addEventListener("input", renderPackages);
  $("packageArchFilter")?.addEventListener("change", () => {
    state.packageArch = $("packageArchFilter").value;
    renderPackages();
  });
  $("packagesBody")?.addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-package-remove]");
    if (!btn) return;
    removePackage(
      btn.dataset.deviceId,
      btn.dataset.packageName,
      btn.dataset.deviceName,
      btn
    ).catch((err) => showAlert(err.message));
  });
  $("installPackageBtn").addEventListener("click", installPackageBatch);

  $("wifiBand").addEventListener("change", () => {
    const chSel = $("wifiChannel");
    if (chSel) chSel.dataset.touched = "1";
    populateWifiChannels($("wifiBand").value, "auto");
  });
  $("wifiChannel").addEventListener("change", () => {
    const chSel = $("wifiChannel");
    if (chSel) chSel.dataset.touched = "1";
  });
  $("wifiReloadBtn").addEventListener("click", () => runAction("wifi_reload", {}, "确认重载 Wi-Fi？无线客户端会短暂断开。"));
  $("wifiSmartConnect").addEventListener("change", syncWifiSmartForm);
  $("wifiBatchSmartConnect").addEventListener("change", syncWifiBatchSmartMode);
  $("wifiForm").addEventListener("submit", (e) => {
    e.preventDefault();
    const raw = Object.fromEntries(new FormData(e.target).entries());
    const smart = !!$("wifiSmartConnect").checked;
    const params = smart ? { smart_connect: true } : { band: raw.band };
    if ((raw.ssid || "").trim()) params.ssid = raw.ssid.trim();
    if (!smart && (raw.channel || "").trim()) params.channel = raw.channel.trim();
    if (raw.encryption !== "") params.encryption = raw.encryption;
    if (raw.key) params.key = raw.key;
    if (raw.enabled !== "") params.enabled = raw.enabled === "true";
    runAction(
      "set_wifi",
      params,
      smart ? "确认按双频合一保存 Wi-Fi 配置（2.4G/5G 同一套参数，梅林启用 Smart Connect）并重载无线？" : "确认保存 Wi-Fi 配置并重载无线？"
    );
  });
  $("wanMode").addEventListener("change", updateWanModeFields);
  $("wanForm").addEventListener("submit", saveWanSettings);
  $("lanForm").addEventListener("submit", saveLanSettings);
  $("wolForm").addEventListener("submit", (e) => {
    e.preventDefault();
    const mac = String(new FormData(e.target).get("mac") || "").trim();
    if (!/^([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}$/.test(mac)) {
      showAlert("请输入正确的 MAC 地址，例如 AA:BB:CC:DD:EE:FF");
      return;
    }
    runAction("wol", { mac });
  });

  populateWifiChannels("2.4G", "auto");
  syncWifiSmartForm();
  syncWifiBatchSmartMode();
  try {
    await refreshAuthStatus();
  } catch (err) {
    $("authChecking")?.classList.add("hidden");
    $("authForm")?.classList.add("hidden");
    $("authSubtitle")?.replaceChildren(document.createTextNode("无法连接管理端"));
    showAuthError(err.message || "认证状态检查失败");
  }
});