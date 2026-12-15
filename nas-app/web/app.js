"use strict";

const state = {
  devices: [],
  deviceId: null,
  snapshot: null,
  overview: null,
  timer: null,
  accessDirty: false,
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

function showAlert(message, ok = false) {
  const box = $("alert");
  if (!message) {
    box.className = "alert hidden";
    box.textContent = "";
    return;
  }
  box.className = ok ? "alert ok" : "alert";
  box.textContent = message;
}

async function api(path, options = {}) {
  const resp = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  let payload = null;
  try {
    payload = await resp.json();
  } catch {
    throw new Error(`HTTP ${resp.status}：响应不是 JSON`);
  }
  if (!resp.ok || payload.ok === false) {
    const error = new Error(payload.error || `HTTP ${resp.status}`);
    error.code = payload.code;
    error.payload = payload;
    throw error;
  }
  return payload;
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
    const raw = key.split(".").reduce((acc, k) => (acc || {})[k], obj);
    const value = render ? render(raw, obj) : escapeHtml(raw);
    return `<div class="k">${escapeHtml(label)}</div><div class="v">${value}</div>`;
  }).join("");
}

function isAllMode() {
  return state.deviceId === "__all__" && state.devices.length > 1;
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
  renderBatchInstallDevices();
}

function currentDevice() {
  if (isAllMode()) return {};
  return state.devices.find((d) => d.id === state.deviceId) || {};
}

function renderBatchInstallDevices() {
  const box = $("batchInstallDevices");
  if (!box) return;
  const firstRender = box.dataset.rendered !== "1";
  const checked = new Set(
    Array.from(box.querySelectorAll("input[type=checkbox]:checked")).map((el) => el.value)
  );
  if (!state.devices.length) {
    box.innerHTML = `<div class="empty">暂无路由器，请先在上方批量添加或配置接入</div>`;
    box.dataset.rendered = "1";
    return;
  }
  box.innerHTML = state.devices.map((d) => {
    const isChecked = firstRender || checked.has(d.id);
    return `<label class="check-item">
      <input type="checkbox" value="${escapeHtml(d.id)}" ${isChecked ? "checked" : ""}>
      <span><strong>${escapeHtml(d.name || d.id)}</strong>
      <span class="muted"> · ${escapeHtml(d.gateway_ip || d.base_url || "-")} · ${d.has_password ? "密码已配置" : "未配置密码"}</span></span>
    </label>`;
  }).join("");
  box.dataset.rendered = "1";
}

function renderAccessInfo() {
  const allMode = isAllMode();
  const d = currentDevice();
  const status = $("accessStatus");
  const form = $("accessForm");
  if (form) {
    form.querySelectorAll("input, button").forEach((el) => { el.disabled = allMode; });
    if (!allMode) {
      form.elements.password.placeholder = d.has_password ? "已配置，留空保持不变" : "请输入密码";
      form.elements.api_token.placeholder = d.has_token ? "已配置，留空保持不变" : "请输入 API Token";
    }
  }
  ["probeBtn", "connectBtn", "installPluginBtn"].forEach((id) => {
    const el = $(id);
    if (el) el.disabled = allMode;
  });
  if (!status) return;
  if (allMode) {
    status.textContent = "当前为全部设备总览，请在顶部下拉菜单选择一台路由器后编辑单台接入配置";
    return;
  }
  if (!d.id) {
    status.textContent = "";
    return;
  }
  const conn = d.last_status === "online" ? "在线" : (d.last_status === "error" ? "采集失败" : "未采集");
  status.textContent = `当前：${conn} · 密码：${d.has_password ? "已配置" : "未配置"} · API Token：${d.has_token ? "已配置" : "未配置"} · 地址 ${d.base_url || "-"}`;
}

function populateAccessForm(force = false) {
  const d = currentDevice();
  const form = $("accessForm");
  if (!form) return;
  if (isAllMode()) {
    form.dataset.deviceId = "";
    return;
  }
  if (!d.id) return;
  const sameDevice = form.dataset.deviceId === d.id;
  if (!force && state.accessDirty && sameDevice) return;
  form.elements.username.value = d.username || "root";
  form.elements.gateway_ip.value = d.gateway_ip || "";
  form.elements.password.value = "";
  form.elements.api_token.value = "";
  form.dataset.deviceId = d.id;
  state.accessDirty = false;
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
  if (!state.deviceId) return;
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
  $("overviewCards").innerHTML = `<div class="empty">${msg}</div>`;
  $("deviceInfo").innerHTML = `<div class="empty">${msg}</div>`;
  $("systemInfo").innerHTML = "";
  $("wanInfo").innerHTML = "";
  $("ppeView").innerHTML = "";
  $("hnatBadge").textContent = "";
  $("hnatBadge").className = "badge";
  $("portsBody").innerHTML = `<tr><td colspan="9" class="empty">${msg}</td></tr>`;
  $("portsCount").textContent = "";
  $("clientsBody").innerHTML = `<tr><td colspan="8" class="empty">${msg}</td></tr>`;
  $("clientsCount").textContent = "";
  $("wifiView").innerHTML = `<div class="empty">${msg}</div>`;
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
    $("aggregateBody").innerHTML = `<tr><td colspan="9" class="empty">暂无路由器，请在“接入”菜单批量添加</td></tr>`;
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
    const statusClass = online ? "online" : (d.last_status === "error" || d.last_status === "offline" ? "offline" : "");
    const wan = d.wan_internet === true
      ? `<span class="signal-good">正常</span>`
      : (d.wan_internet === false
        ? `<span class="signal-bad">异常</span>`
        : escapeHtml(d.wan_status || "-"));
    return `<tr>
      <td><button class="link-btn" data-device-id="${escapeHtml(d.id)}">${escapeHtml(d.name || d.id)}</button>
        <div class="muted">${escapeHtml(d.gateway_ip || d.base_url || "-")}</div></td>
      <td><span class="status-dot"><span class="dot ${statusClass}"></span>${escapeHtml(statusMap[d.last_status] || d.last_status || "-")}</span></td>
      <td>${escapeHtml(d.model || "-")}<div class="muted">${escapeHtml(d.firmware || "-")}</div></td>
      <td>${fmtPct(d.cpu_usage_pct)}</td>
      <td>${fmtPct(d.memory_usage_pct)}<div class="muted">${formatBytes(d.memory_used)} / ${formatBytes(d.memory_total)}</div></td>
      <td>${escapeHtml(d.conntrack_count ?? "-")}<div class="muted">/ ${escapeHtml(d.conntrack_max ?? "-")}</div></td>
      <td>${escapeHtml(d.clients_online ?? "-")}<div class="muted">共 ${escapeHtml(d.clients_total ?? "-")}</div></td>
      <td>${wan}</td>
      <td>${escapeHtml(d.last_ts || "-")}${d.error ? `<div class="muted signal-bad">${escapeHtml(d.error)}</div>` : ""}</td>
    </tr>`;
  }).join("");
}

function renderAllModePlaceholders() {
  const msg = "总览模式下请先在顶部下拉菜单选择一台路由器";
  $("portsCount").textContent = "";
  $("portsBody").innerHTML = `<tr><td colspan="9" class="empty">${msg}</td></tr>`;
  $("clientsCount").textContent = "";
  $("clientsBody").innerHTML = `<tr><td colspan="8" class="empty">${msg}</td></tr>`;
  $("wifiView").innerHTML = `<div class="empty">${msg}</div>`;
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
  ]);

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
  $("wanInfo").innerHTML = kv(wan, [
    ["状态", "status"],
    ["互联网", "internet", (v) => v ? `<span class="signal-good">正常</span>` : `<span class="signal-bad">异常</span>`],
    ["协议", "proto"],
    ["WAN IP", "ip"],
    ["网关", "gateway"],
    ["DNS", "dns", (v) => escapeHtml(Array.isArray(v) && v.length ? v.join(", ") : "-")],
    ["接口设备", "device"],
    ["运行时长", "uptime_sec", fmtUptime],
    ["备注", "note"],
  ]);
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
  const kindLabel = { lan: "LAN", wan: "WAN", cpu: "CPU 内部口", bridge: "网桥", wifi: "Wi-Fi" };
  $("portsBody").innerHTML = ports.map((p) => {
    const up = p.carrier === true || p.link === "up";
    const speed = p.speed_mbps
      ? `${p.speed_mbps} Mbps${p.duplex ? ` / ${p.duplex}` : ""}`
      : (p.wireless_rate_mbps ? `${p.wireless_rate_mbps} Mbps（无线）` : "—");
    const extra = [];
    if (p.ssid) extra.push(`SSID ${p.ssid}`);
    if (p.rx_errs || p.tx_errs) extra.push(`错包 ${p.rx_errs || 0}/${p.tx_errs || 0}`);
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
  if (isAllMode()) {
    renderAllModePlaceholders();
    return;
  }
  const d = data();
  const clients = d ? (d.clients || []) : [];
  $("clientsCount").textContent = `${clients.length} 台`;
  if (!clients.length) {
    $("clientsBody").innerHTML = `<tr><td colspan="8" class="empty">暂无终端数据</td></tr>`;
    return;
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
    return `<tr>
      <td>${escapeHtml(c.name || "未命名")}</td>
      <td>${escapeHtml(c.ip)}</td>
      <td>${escapeHtml(c.mac)}</td>
      <td>${escapeHtml(c.connection || "-")}</td>
      <td class="${signalClass(c.rssi_dbm)}">${escapeHtml(rssi)}</td>
      <td>${escapeHtml(rate)}</td>
      <td>${traffic}</td>
      <td><span class="status-dot"><span class="dot ${c.online === false ? "offline" : "online"}"></span>${c.online === false ? "离线" : "在线"}</span></td>
    </tr>`;
  }).join("");
}

function renderWifi() {
  if (isAllMode()) {
    renderAllModePlaceholders();
    return;
  }
  const d = data();
  const radios = d ? (d.wifi || []) : [];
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
  if (isAllMode()) {
    renderAggregate();
    renderAllModePlaceholders();
    return;
  }
  $("aggregatePanel").classList.add("hidden");
  $("detailOverview").classList.remove("hidden");
  renderOverview();
  renderPorts();
  renderClients();
  renderWifi();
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
  document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
  document.querySelectorAll(".view").forEach((v) => v.classList.toggle("active", v.dataset.view === tab));
  if (tab === "events") loadEvents().catch((e) => showAlert(e.message));
  if (tab === "audit") loadAudit().catch((e) => showAlert(e.message));
  if (tab === "backup") loadBackups().catch((e) => showAlert(e.message));
  if (tab === "access") {
    renderAccessInfo();
    populateAccessForm(false);
  }
}

async function saveAccessForm(showSuccess = true) {
  if (isAllMode()) {
    showAlert("请先在顶部下拉菜单选择一台具体路由器，再编辑单台接入配置");
    return false;
  }
  const btn = $("saveAccessBtn");
  const form = $("accessForm");
  const raw = Object.fromEntries(new FormData(form).entries());
  const payload = {
    username: String(raw.username || "").trim(),
    gateway_ip: String(raw.gateway_ip || "").trim(),
    password: String(raw.password || ""),
    api_token: String(raw.api_token || "").trim(),
  };
  if (!payload.username) {
    showAlert("请填写用户名");
    return false;
  }
  if (!payload.gateway_ip) {
    showAlert("请填写路由器网关 IP");
    return false;
  }
  btn.disabled = true;
  btn.textContent = "保存中...";
  try {
    const result = await api(`/api/devices/${encodeURIComponent(state.deviceId)}/settings`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
    state.accessDirty = false;
    await loadDevices();
    populateAccessForm(true);
    await loadState();
    if (showSuccess) {
      if (result.poll && result.poll.ok === false) {
        showAlert(`接入配置已保存，但巡检失败：${result.poll.error}`);
      } else {
        showAlert("接入配置已保存并已生效", true);
      }
    }
    return true;
  } catch (err) {
    showAlert(`保存接入配置失败：${err.message}`);
    return false;
  } finally {
    btn.disabled = false;
    btn.textContent = "保存接入配置";
  }
}

async function saveAccessSettings(event) {
  event.preventDefault();
  await saveAccessForm(true);
}

async function installPlugin() {
  if (isAllMode()) {
    showAlert("请先在顶部下拉菜单选择一台具体路由器，或使用下方“批量安装”");
    return;
  }
  if (state.accessDirty) {
    const saved = await saveAccessForm(false);
    if (!saved) return;
  }
  const btn = $("installPluginBtn");
  const output = $("installResult");
  btn.disabled = true;
  btn.textContent = "安装中...";
  output.textContent = "正在通过 SSH 连接路由器，检测架构并安装插件，请稍候...";
  try {
    const payload = await api(`/api/devices/${encodeURIComponent(state.deviceId)}/install-plugin`, {
      method: "POST",
      body: "{}",
    });
    const result = payload.result || {};
    const lines = [
      `安装成功：${result.model || "路由器"}（${result.arch} / ${result.package_manager}）`,
      `插件包：${result.package}（sha256 ${result.package_sha256 || "-"}）`,
      `路由器插件版本：${result.agent_version || "-"}，NAS 巡检验证：${result.verified ? "通过" : "未验证"}`,
      "",
      result.log || "",
    ];
    output.textContent = lines.join("\n");
    state.accessDirty = false;
    await loadDevices();
    await loadState();
    showAlert("路由器插件安装并验证成功", true);
  } catch (err) {
    const detail = err.payload && err.payload.output ? `\n\n--- 安装日志 ---\n${err.payload.output}` : "";
    output.textContent = `安装失败：${err.message}${detail}`;
    showAlert(`插件安装失败：${err.message}`);
    await loadState().catch(() => {});
  } finally {
    btn.disabled = false;
    btn.textContent = "一键安装 / 更新路由器插件";
  }
}

async function batchAddDevices(event) {
  event.preventDefault();
  const btn = $("batchAddBtn");
  const output = $("batchAddResult");
  const status = $("batchAddStatus");
  const text = String($("batchAddText").value || "").trim();
  if (!text) {
    showAlert("请填写要批量添加的路由器，每行一台");
    return;
  }
  btn.disabled = true;
  btn.textContent = "添加中...";
  status.textContent = "正在保存路由器配置...";
  const wasMulti = state.devices.length > 1;
  try {
    const payload = await api("/api/devices/batch", {
      method: "POST",
      body: JSON.stringify({ text }),
    });
    const results = payload.results || [];
    const lines = [
      `批量添加完成：新增 ${payload.added ?? 0} 台，更新 ${payload.updated ?? 0} 台，失败 ${payload.failed ?? 0} 台`,
      "",
    ];
    for (const r of results) {
      if (r.ok) {
        lines.push(`[成功] 第 ${r.line} 行 ${r.action === "added" ? "新增" : "更新"}：${r.name} -> ${r.gateway_ip}（${r.id}）`);
      } else {
        lines.push(`[失败] 第 ${r.line} 行 ${r.name || ""} ${r.gateway_ip || ""}：${r.error || "未知错误"}`);
      }
    }
    output.textContent = lines.join("\n");
    status.textContent = `新增 ${payload.added ?? 0}，更新 ${payload.updated ?? 0}，失败 ${payload.failed ?? 0}`;
    $("batchAddText").value = "";
    const nextDevices = payload.devices || [];
    if (!wasMulti && nextDevices.length > 1) state.deviceId = "__all__";
    await loadDevices();
    await loadState();
    showAlert(`批量添加完成：新增 ${payload.added ?? 0} 台，更新 ${payload.updated ?? 0} 台，失败 ${payload.failed ?? 0} 台`, (payload.failed ?? 0) === 0);
  } catch (err) {
    const payload = err.payload || {};
    const results = payload.results || [];
    if (results.length) {
      output.textContent = results.map((r) => r.ok
        ? `[成功] 第 ${r.line} 行 ${r.action === "added" ? "新增" : "更新"}：${r.name} -> ${r.gateway_ip}（${r.id}）`
        : `[失败] 第 ${r.line} 行 ${r.name || ""} ${r.gateway_ip || ""}：${r.error || "未知错误"}`
      ).join("\n");
    } else {
      output.textContent = `批量添加失败：${err.message}`;
    }
    status.textContent = "批量添加失败";
    showAlert(`批量添加失败：${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "批量添加";
  }
}

async function batchInstallPlugins() {
  const box = $("batchInstallDevices");
  const deviceIds = Array.from(box.querySelectorAll("input[type=checkbox]:checked")).map((el) => el.value);
  if (!deviceIds.length) {
    showAlert("请至少勾选一台路由器");
    return;
  }
  const btn = $("batchInstallBtn");
  const output = $("batchInstallResult");
  const status = $("batchInstallStatus");
  btn.disabled = true;
  btn.textContent = "批量安装中...";
  status.textContent = `共 ${deviceIds.length} 台，正在依次安装...`;
  output.textContent = `正在通过 SSH 依次安装 ${deviceIds.length} 台路由器的插件，请稍候...`;
  try {
    const payload = await api("/api/devices/install-plugin-batch", {
      method: "POST",
      body: JSON.stringify({ device_ids: deviceIds }),
    });
    const results = payload.results || [];
    const lines = [
      `批量安装完成：成功 ${payload.success ?? 0} 台，失败 ${payload.failed ?? 0} 台`,
      "",
    ];
    for (const r of results) {
      if (r.ok) {
        const res = r.result || {};
        lines.push(`[成功] ${r.name}（${r.device_id}）：${res.package || "-"} · 版本 ${res.agent_version || res.package_version || "-"} · 验证 ${res.verified ? "通过" : "未验证"}`);
        if (r.log) lines.push(r.log);
      } else {
        lines.push(`[失败] ${r.name}（${r.device_id}）：${r.error || "未知错误"}`);
        if (r.output) lines.push(r.output);
      }
      lines.push("");
    }
    output.textContent = lines.join("\n");
    status.textContent = `成功 ${payload.success ?? 0} 台，失败 ${payload.failed ?? 0} 台`;
    await loadDevices();
    await loadState();
    showAlert(`批量安装完成：成功 ${payload.success ?? 0} 台，失败 ${payload.failed ?? 0} 台`, (payload.failed ?? 0) === 0);
  } catch (err) {
    output.textContent = `批量安装失败：${err.message}`;
    status.textContent = "批量安装失败";
    showAlert(`批量安装失败：${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "批量安装选中路由器插件";
  }
}

async function switchToDevice(deviceId) {
  state.deviceId = deviceId;
  state.accessDirty = false;
  const select = $("deviceSelect");
  if (select) select.value = deviceId;
  await loadState();
  await loadDevices();
  populateAccessForm(true);
  renderAccessInfo();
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
  $("batchAddForm").addEventListener("submit", batchAddDevices);
  $("batchInstallBtn").addEventListener("click", batchInstallPlugins);
  $("pollBtn").addEventListener("click", () => pollNow(false));
  $("refreshEvents").addEventListener("click", () => loadEvents().catch((e) => showAlert(e.message)));
  $("refreshAudit").addEventListener("click", () => loadAudit().catch((e) => showAlert(e.message)));
  $("backupBtn").addEventListener("click", () => runAction("backup"));
  $("rebootBtn").addEventListener("click", () => runAction("reboot", {}, "确认重启路由器？设备会断开网络约 1 分钟后恢复。"));
  $("probeBtn").addEventListener("click", probeDevice);
  $("connectBtn").addEventListener("click", connectDevice);
  $("accessForm").addEventListener("input", () => { state.accessDirty = true; });
  $("accessForm").addEventListener("submit", saveAccessSettings);
  $("installPluginBtn").addEventListener("click", installPlugin);
  $("wifiReloadBtn").addEventListener("click", () => runAction("wifi_reload", {}, "确认重载 Wi-Fi？无线客户端会短暂断开。"));
  $("wifiForm").addEventListener("submit", (e) => {
    e.preventDefault();
    const raw = Object.fromEntries(new FormData(e.target).entries());
    const params = { band: raw.band };
    if ((raw.ssid || "").trim()) params.ssid = raw.ssid.trim();
    if ((raw.channel || "").trim()) params.channel = raw.channel.trim();
    if (raw.key) params.key = raw.key;
    if (raw.enabled !== "") params.enabled = raw.enabled === "true";
    if (Object.keys(params).length <= 1) {
      showAlert("请至少填写 SSID、信道、开关或密码中的一项");
      return;
    }
    runAction("set_wifi", params, "确认保存 Wi-Fi 配置并重载无线？");
  });
  $("wolForm").addEventListener("submit", (e) => {
    e.preventDefault();
    const mac = String(new FormData(e.target).get("mac") || "").trim();
    if (!/^([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}$/.test(mac)) {
      showAlert("请输入正确的 MAC 地址，例如 AA:BB:CC:DD:EE:FF");
      return;
    }
    runAction("wol", { mac });
  });

  try {
    await loadDevices();
    await loadState();
    const d = currentDevice();
    if (!d.last_ts && d.id) {
      await pollNow(true);
    }
  } catch (err) {
    showAlert(`初始化失败：${err.message}`);
  }
  startAutoRefresh();
});