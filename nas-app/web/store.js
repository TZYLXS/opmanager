(function () {
  "use strict";
  var DATA = window.OPENWRT_STORE_DATA;
  var root = document.getElementById("opStore");
  if (!DATA || !root) return;

  var SYSTEM_LABELS = {all:"全部系统", openwrt:"OpenWRT / QWRT", merlin:"ASUSWRT-Merlin", universal:"全平台通用"};
  var CAT_ICONS = {
    "系统管理":"/store-assets/icon-cat-sys.png",
    "系统工具":"/store-assets/icon-cat-tool.png",
    "网络增强":"/store-assets/icon-cat-net.png",
    "基础库":"/store-assets/icon-cat-lib.png",
    "远程控制":"/store-assets/icon-cat-remote.png",
    "基础组件":"/store-assets/icon-cat-core.png",
    "多媒体":"/store-assets/icon-cat-media.png",
    "界面主题":"/store-assets/icon-cat-theme.png",
    "安全隐私":"/store-assets/icon-cat-privacy.png"
  };
  var CURATED_ALIASES = {
    opmanager: ["opmanager", "luci-app-openwrt-manager"],
    openclash: ["openclash", "luci-app-openclash"],
    adblock: ["adblock", "luci-app-adblock"],
    ddns: ["ddns", "luci-app-ddns"],
    wireguard: ["wireguard", "luci-app-wireguard", "wireguard-tools"],
    diskman: ["diskman", "luci-app-diskman"],
    ssid: ["ssid"],
    kuainiao: ["kuainiao"],
    ddnspod: ["ddnspod"]
  };
  var SOURCE_NAMES = {archive:"官方归档", tuna:"清华 TUNA", pku:"北大镜像"};
  var state = {nav:"home", category:"", system:"all", status:"all", query:"", page:1, pageSize:20};
  var livePresence = {};
  var liveDevices = [];
  var liveErrors = [];
  var liveLoaded = false;
  var liveLoading = false;
  var activeApp = null;

  var drawer = document.getElementById("storeDetailDrawer");
  var backdrop = document.getElementById("storeDrawerBackdrop");
  var installPanel = document.getElementById("storeInstallPanel");
  var uninstallPanel = document.getElementById("storeUninstallPanel");
  var installList = document.getElementById("storeInstallDevices");
  var uninstallList = document.getElementById("storeUninstallDevices");
  var installResult = document.getElementById("storeInstallResult");
  var uninstallResult = document.getElementById("storeUninstallResult");
  var grid = document.getElementById("storeGrid");
  var resultCount = document.getElementById("storeResultCount");
  var sectionTitle = document.getElementById("storeSectionTitle");
  var sectionSub = document.getElementById("storeSectionSub");
  var emptyState = document.getElementById("storeEmpty");
  var searchInput = document.getElementById("storeSearch");
  var pageRange = document.getElementById("storePageRange");
  var pageInfo = document.getElementById("storePageInfo");
  var pagePrev = document.getElementById("storePagePrev");
  var pageNext = document.getElementById("storePageNext");

  function escHtml(s) {
    return String(s == null ? "" : s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;").replace(/'/g,"&#39;");
  }
  function fmtNum(n) { return Number(n || 0).toLocaleString("en-US"); }
  function formatSize(kb) {
    if (!kb) return "";
    return kb >= 1024 ? (kb / 1024).toFixed(1) + " MB" : kb + " KB";
  }
  function notify(msg, ok) {
    if (typeof window.showAlert === "function") window.showAlert(msg, !!ok);
    else if (window.console && console.log) console.log(msg);
  }
  function systemLabel(app) {
    if (!app.curated) return "OpenWRT / QWRT";
    if (app.system === "all") return "全平台通用";
    return SYSTEM_LABELS[app.system] || "全平台通用";
  }
  function sourceNames(mask) {
    var out = [];
    (DATA.meta.sources || []).forEach(function (s, i) { if (mask & (1 << i)) out.push(SOURCE_NAMES[s] || s); });
    return out;
  }
  function popcount(n) {
    var c = 0; while (n) { c += n & 1; n >>= 1; } return c;
  }

  // 15 个精选应用 + 13,142 个三源合并软件包
  var curated = (DATA.curated || []).map(function (c, idx) {
    return {
      id: "app:" + c.name,
      name: c.name,
      title: c.title,
      icon: c.icon || "/store-assets/icon-default.png",
      status: c.statusDefault || "available",
      statusDefault: c.statusDefault || "available",
      version: c.version || "-",
      rating: c.rating || "-",
      size: c.size || "-",
      devices: c.devices || "当前设备",
      desc: c.desc || "",
      category: c.category || "系统管理",
      system: c.system || "merlin",
      systems: (c.systems && c.systems.length ? c.systems : [c.system || "merlin"]),
      curated: true,
      order: idx,
      installedOn: [],
      deviceCount: 0,
      deviceSummary: c.devices || "",
      searchText: [c.name, c.title, c.desc, c.category, (c.systems || []).join(" "), c.devices].join(" ").toLowerCase()
    };
  });
  var packages = (DATA.rows || []).map(function (row, idx) {
    var name = row[0] || "";
    var version = row[1] || "";
    var feed = DATA.feeds[row[2]] || "other";
    var category = DATA.categories[row[3]] || "系统管理";
    var section = DATA.sections[row[4]] || "other";
    var sizeKb = row[5] || 0;
    var mask = row[6] || 0;
    var versionCount = row[7] || 0;
    var firstVersion = row[8] || "";
    var latestVersion = row[9] || "";
    var feedsCsv = row[10] || feed;
    var seenCount = row[11] || 0;
    var sourcePath = row[12] || "";
    var url = row[13] || "";
    var desc = (DATA.descs && DATA.descs[name]) || "";
    return {
      id: "pkg:" + name,
      name: name,
      title: name,
      icon: CAT_ICONS[category] || "/store-assets/icon-cat-sys.png",
      status: "available",
      version: version,
      rating: "",
      size: formatSize(sizeKb),
      sizeKb: sizeKb,
      devices: "",
      desc: desc,
      category: category,
      system: "openwrt",
      systems: ["openwrt"],
      curated: false,
      order: idx,
      feed: feed,
      section: section,
      arch: (DATA.meta && DATA.meta.arch) || "aarch64_cortex-a53",
      release: (DATA.meta && DATA.meta.release_range) || "19.07.0 — 25.12.6",
      sources: sourceNames(mask),
      sourceMask: mask,
      sourceCount: popcount(mask),
      versionCount: versionCount,
      firstVersion: firstVersion,
      latestVersion: latestVersion,
      feedsCsv: feedsCsv,
      seenCount: seenCount,
      sourcePath: sourcePath,
      url: url,
      installedOn: [],
      deviceCount: 0,
      deviceSummary: "",
      searchText: [name, desc, feed, category, section, version, feedsCsv, "openwrt", firstVersion, latestVersion].join(" ").toLowerCase()
    };
  });
  var allApps = curated.concat(packages);

  function matches(app) {
    var status = app.status;
    if (state.nav === "installed" && status !== "installed" && status !== "update") return false;
    if (state.nav === "update" && status !== "update") return false;
    if (state.category && app.category !== state.category) return false;
    if (state.system !== "all") {
      if (state.system === "universal") {
        if (app.system !== "all") return false;
      } else if (app.systems.indexOf(state.system) === -1) {
        return false;
      }
    }
    if (state.status !== "all") {
      if (state.status === "installed") {
        if (status !== "installed" && status !== "update") return false;
      } else if (state.status !== status) {
        return false;
      }
    }
    if (state.query && app.searchText.indexOf(state.query) === -1) return false;
    return true;
  }

  function sortApps(list) {
    var homeMode = state.nav === "home" && !state.category && !state.query && state.system === "all" && state.status === "all";
    return list.slice().sort(function (a, b) {
      if (homeMode) {
        if (a.curated !== b.curated) return a.curated ? -1 : 1;
        if (a.curated && b.curated) return a.order - b.order;
      } else {
        var d = (b.deviceCount || 0) - (a.deviceCount || 0);
        if (d) return d;
        if (a.curated !== b.curated) return a.curated ? -1 : 1;
        var si = (b.status === "installed" ? 1 : 0) - (a.status === "installed" ? 1 : 0);
        if (si) return si;
        if (a.curated && b.curated) return a.order - b.order;
      }
      var dd = (b.deviceCount || 0) - (a.deviceCount || 0);
      if (dd) return dd;
      return a.name.localeCompare(b.name);
    });
  }

  function statusText(status) {
    return status === "installed" ? "已安装" : status === "update" ? "可更新" : "未安装";
  }

  function renderCard(app) {
    var status = app.status;
    var statusCls = status === "available" ? "" : status;
    var action = status === "installed" ? "open" : status === "update" ? "update" : "install";
    var actionText = status === "installed" ? "打开" : status === "update" ? "更新" : "安装";
    var actionCls = status === "installed" ? "installed" : "";
    var subLeft = app.curated ? systemLabel(app) : "OpenWRT / QWRT";
    var devTitle = app.installedOn && app.installedOn.length
      ? app.installedOn.map(function (m) { return m.device_name || m.device_id; }).join("、")
      : (app.devices || "");
    var devCls = app.deviceCount >= 2 ? " multi" : "";
    var metric;
    if (app.curated) {
      var devText = app.deviceSummary || app.devices || "未安装";
      metric = '<span class="star-glyph">★</span><span>' + escHtml(app.rating) + '</span><span>·</span>' +
        '<span class="device-count' + devCls + '" title="' + escHtml(devTitle) + '">' + escHtml(devText) + '</span>';
    } else if (app.installedOn.length) {
      var devText2 = app.deviceSummary || (app.deviceCount + " 台设备");
      metric = '<span class="feed-mini">' + escHtml(app.feed) + '</span>' +
        (app.size ? '<span>·</span><span>' + escHtml(app.size) + '</span>' : '') +
        '<span>·</span><span class="device-count' + devCls + '" title="' + escHtml(devTitle) + '">' + escHtml(devText2) + '</span>';
    } else {
      metric = '<span class="feed-mini">' + escHtml(app.feed) + '</span><span>·</span>' +
        '<span>' + escHtml(app.sourceCount + " 源") + '</span><span>·</span><span>' + escHtml(app.versionCount + " 版本") + '</span>';
    }
    return '<article class="app-card" tabindex="0" role="button" data-id="' + escHtml(app.id) + '">' +
      '<div class="card-top"><div class="app-icon"><img src="' + escHtml(app.icon) + '" alt="' + escHtml(app.title) + '" loading="lazy"></div>' +
      '<div class="app-heading"><div class="app-title-row"><span class="app-title" title="' + escHtml(app.title) + '">' + escHtml(app.title) + '</span>' +
      '<span class="status-pill ' + statusCls + '">' + statusText(status) + '</span></div>' +
      '<div class="app-sub"><span>' + escHtml(subLeft) + '</span><span class="sep">·</span><span title="' + escHtml(app.version) + '">' + escHtml(app.version) + '</span></div></div></div>' +
      '<p class="app-desc">' + escHtml(app.desc || "暂无描述") + '</p>' +
      '<div class="card-foot"><span class="metric">' + metric + '</span>' +
      '<button class="btn small ' + actionCls + '" type="button" data-action="' + action + '">' + actionText + '</button></div></article>';
  }

  function sectionLabel() {
    if (state.category) return state.category;
    if (state.nav === "installed") return "已安装应用";
    if (state.nav === "update") return "可更新应用";
    if (state.system !== "all") return SYSTEM_LABELS[state.system] + " 应用";
    if (state.nav === "all") return "全部应用";
    return "商店应用";
  }

  function sectionSubText(total) {
    var parts = [];
    if (state.nav === "home" && !state.category && state.system === "all" && state.status === "all" && !state.query) {
      parts.push("三源合并 " + fmtNum(DATA.meta.total) + " 包");
      if (liveLoaded) parts.push("实时设备 " + liveDevices.filter(function (d) { return d.ok; }).length + " 台");
      parts.push("多设备同装优先");
      return parts.join(" · ");
    }
    parts.push(state.system === "all" ? "全部架构" : "架构：" + SYSTEM_LABELS[state.system]);
    if (state.category) parts.push("分类：" + state.category);
    if (state.status !== "all") parts.push("状态：" + (state.status === "installed" ? "已安装" : "未安装"));
    if (state.query) parts.push("搜索：" + state.query);
    parts.push("共 " + fmtNum(total) + " 个应用");
    if (state.nav !== "home" || state.category) parts.push("多设备同装置顶");
    return parts.join(" · ");
  }

  function refreshCounts() {
    var installed = 0, available = 0, update = 0;
    var sysCounts = {all:0, openwrt:0, merlin:0, universal:0};
    var catCounts = {};
    allApps.forEach(function (app) {
      if (app.status === "installed") installed++;
      else if (app.status === "update") { installed++; update++; }
      else available++;
      sysCounts.all++;
      if (app.systems.indexOf("openwrt") !== -1) sysCounts.openwrt++;
      if (app.systems.indexOf("merlin") !== -1) sysCounts.merlin++;
      if (app.system === "all") sysCounts.universal++;
      catCounts[app.category] = (catCounts[app.category] || 0) + 1;
    });
    function setNum(sel, val) {
      var el = root.querySelector(sel);
      if (el) el.textContent = fmtNum(val);
    }
    setNum('[data-store-nav="all"] .count', allApps.length);
    setNum('[data-store-nav="installed"] .count', installed);
    setNum('[data-store-nav="update"] .count', update);
    root.querySelectorAll("[data-store-cat]").forEach(function (btn) {
      var c = btn.getAttribute("data-store-cat");
      var n = btn.querySelector(".count");
      if (n) n.textContent = fmtNum(catCounts[c] || 0);
    });
    root.querySelectorAll("[data-store-sys]").forEach(function (chip) {
      var s = chip.getAttribute("data-store-sys") || "all";
      var n = chip.querySelector(".n");
      if (n) n.textContent = fmtNum(sysCounts[s] || 0);
    });
    root.querySelectorAll("[data-store-status]").forEach(function (chip) {
      var st = chip.getAttribute("data-store-status") || "all";
      var n = chip.querySelector(".n");
      if (n) n.textContent = fmtNum(st === "all" ? allApps.length : st === "installed" ? installed : st === "update" ? update : available);
    });
  }

  function setActiveSidebar() {
    root.querySelectorAll("[data-store-nav],[data-store-cat]").forEach(function (btn) {
      var nav = btn.getAttribute("data-store-nav");
      var cat = btn.getAttribute("data-store-cat");
      var active = false;
      if (nav && !state.category && nav === state.nav) active = true;
      if (cat && state.category === cat) active = true;
      btn.classList.toggle("active", active);
    });
    root.querySelectorAll("[data-store-sys]").forEach(function (chip) {
      chip.classList.toggle("active", (chip.getAttribute("data-store-sys") || "all") === state.system);
    });
    root.querySelectorAll("[data-store-status]").forEach(function (chip) {
      chip.classList.toggle("active", (chip.getAttribute("data-store-status") || "all") === state.status);
    });
  }

  function applyFilter(resetPage) {
    if (resetPage !== false) state.page = 1;
    var filtered = sortApps(allApps.filter(matches));
    var total = filtered.length;
    var pages = Math.max(1, Math.ceil(total / state.pageSize));
    if (state.page > pages) state.page = pages;
    if (state.page < 1) state.page = 1;
    var start = (state.page - 1) * state.pageSize;
    var end = Math.min(total, start + state.pageSize);
    if (grid) grid.innerHTML = filtered.slice(start, end).map(renderCard).join("");
    if (emptyState) emptyState.classList.toggle("hidden", total !== 0);
    if (resultCount) resultCount.textContent = fmtNum(total);
    if (sectionTitle) sectionTitle.textContent = sectionLabel();
    if (sectionSub) sectionSub.textContent = sectionSubText(total);
    if (pageRange) pageRange.textContent = total ? ("显示第 " + fmtNum(start + 1) + "–" + fmtNum(end) + " 条，共 " + fmtNum(total) + " 个") : "共 0 个";
    if (pageInfo) pageInfo.textContent = state.page + " / " + pages;
    if (pagePrev) pagePrev.disabled = state.page <= 1;
    if (pageNext) pageNext.disabled = state.page >= pages;
    refreshCounts();
    setActiveSidebar();
  }

  function updateLiveInfo() {
    var box = document.getElementById("storeLiveNote");
    if (!box) return;
    if (!liveLoaded) {
      box.innerHTML = liveLoading ? "正在读取局域网设备插件应用列表…" : "打开本页后自动读取设备应用";
      return;
    }
    var okDevs = liveDevices.filter(function (d) { return d.ok; });
    var lines = [];
    lines.push("实时设备：<b>" + okDevs.length + " 台在线</b>" +
      (okDevs.length ? "（" + okDevs.map(function (d) { return escHtml((d.device_name || d.device_id) + " " + (d.count || 0)); }).join("、") + "）" : ""));
    if (liveErrors.length) {
      lines.push('<span class="err">读取失败：' + liveErrors.map(function (e) {
        var msg = String(e.error || "读取失败");
        var m = msg.match(/\[Errno \d+\]\s*(.+)$/);
        if (m) msg = "连接失败（" + m[1].split(/[。；\n]/)[0].replace(/[。.]$/, "") + "）";
        else if (msg.length > 68) msg = msg.slice(0, 67) + "…";
        return escHtml((e.device_name || e.device_id || "未知设备") + "：" + msg);
      }).join("；") + "</span>");
    }
    box.innerHTML = lines.join("<br>");
  }

  function setLivePackages(payload) {
    liveLoading = false;
    liveLoaded = true;
    var payloadDeviceId = String((payload && payload.device_id) || "");
    var fallbackDeviceName = payloadDeviceId || "路由器";
    var devSel = document.getElementById("deviceSelect");
    if (devSel && devSel.selectedOptions && devSel.selectedOptions[0]) {
      var selText = String(devSel.selectedOptions[0].textContent || "").trim();
      if (selText && selText !== "全部设备（总览）") fallbackDeviceName = selText;
    }
    liveDevices = (payload && Array.isArray(payload.devices)) ? payload.devices : [];
    liveErrors = (payload && Array.isArray(payload.device_errors)) ? payload.device_errors : [];
    var rawPackages = (payload && Array.isArray(payload.packages)) ? payload.packages : [];
    if (!liveDevices.length && payloadDeviceId) {
      liveDevices = [{device_id: payloadDeviceId, device_name: fallbackDeviceName, ok: true, manager: (payload && payload.manager) || "", count: rawPackages.length}];
    }
    livePresence = {};
    rawPackages.forEach(function (p) {
      var name = String(p.name || "").trim();
      if (!name) return;
      var entry = {
        device_id: String(p.device_id || payloadDeviceId || ""),
        device_name: String(p.device_name || fallbackDeviceName || p.device_id || "路由器"),
        pkg_name: name,
        version: String(p.version || ""),
        arch: String(p.arch || "")
      };
      if (!livePresence[name]) livePresence[name] = [];
      livePresence[name].push(entry);
    });
    allApps.forEach(function (app) {
      var matches = [];
      if (app.curated) {
        var aliases = CURATED_ALIASES[app.name] || [app.name];
        aliases.forEach(function (an) {
          (livePresence[an] || []).forEach(function (e) {
            if (!matches.some(function (m) { return m.device_id === e.device_id; })) matches.push(e);
          });
        });
      } else {
        matches = (livePresence[app.name] || []).slice();
      }
      app.installedOn = matches;
      app.deviceCount = matches.length;
      if (matches.length) {
        app.status = "installed";
        app.deviceSummary = matches.length >= 2 ? matches.length + " 台设备" : (matches[0].device_name || "1 台设备");
      } else {
        app.status = "available";
        app.deviceSummary = app.curated ? (app.devices || "未安装") : "";
      }
    });
    var opm = allApps.filter(function (a) { return a.id === "app:opmanager"; })[0];
    var heroPill = document.getElementById("storeHeroInstalled");
    if (heroPill && opm) {
      heroPill.textContent = opm.deviceCount ? (opm.deviceCount + " 台在线设备已安装") : "暂未读取到在线设备安装";
    }
    updateLiveInfo();
    if (activeApp) {
      var fresh = allApps.filter(function (a) { return a.id === activeApp.id; })[0];
      if (fresh) activeApp = fresh;
      if (fresh && drawer && drawer.classList.contains("open")) renderDrawer(fresh);
    }
    applyFilter(false);
  }

  function setLiveError(message) {
    liveLoading = false;
    liveLoaded = false;
    var box = document.getElementById("storeLiveNote");
    if (box) box.innerHTML = '<span class="err">读取设备应用失败：' + escHtml(message || "未知错误") + "</span>";
  }

  function setLoading(loading) {
    liveLoading = !!loading;
    if (loading) updateLiveInfo();
  }

  function openUploadPanel() {
    closeDrawer();
    var dialog = document.getElementById("storeUploadDialog");
    if (dialog) {
      if (!dialog.open) {
        if (typeof dialog.showModal === "function") dialog.showModal();
        else dialog.setAttribute("open", "");
      }
      var fileInput = document.getElementById("packageFile");
      if (fileInput) fileInput.focus({preventScroll:true});
    }
  }

  async function uninstallMatch(app, match, btn) {
    if (!match || !match.device_id || !match.pkg_name) return;
    var label = match.device_name ? "“" + match.device_name + "”上的" : "";
    if (!window.confirm("确认从" + label + "卸载应用“" + match.pkg_name + "”？")) return;
    if (btn) { btn.disabled = true; btn.textContent = "卸载中..."; }
    notify("正在卸载 " + match.pkg_name + " ...");
    try {
      if (typeof window.api !== "function") throw new Error("管理端接口不可用");
      await window.api("/api/packages/uninstall", {
        method: "POST",
        body: JSON.stringify({device_id: match.device_id, name: match.pkg_name})
      });
      notify("已卸载 " + match.pkg_name, true);
      if (typeof window.loadPackages === "function") await window.loadPackages();
    } catch (err) {
      notify("卸载失败：" + (err && err.message ? err.message : err));
      if (btn) { btn.disabled = false; btn.textContent = "卸载"; }
    }
  }

  function hideInstallPanel() {
    if (installPanel) installPanel.classList.add("hidden");
  }
  function hideUninstallPanel() {
    if (uninstallPanel) uninstallPanel.classList.add("hidden");
  }
  function resetDevicePanels() {
    hideInstallPanel();
    hideUninstallPanel();
    if (installResult) { installResult.classList.add("hidden"); installResult.textContent = ""; }
    if (uninstallResult) { uninstallResult.classList.add("hidden"); uninstallResult.textContent = ""; }
  }

  function updateInstallSelectionHint() {
    var hint = document.getElementById("storeInstallHint");
    if (!hint || !installList) return;
    var all = installList.querySelectorAll("input[data-store-install-device]");
    var online = 0, checked = 0;
    all.forEach(function (el) {
      if (!el.disabled) { online++; if (el.checked) checked++; }
    });
    hint.textContent = online ? ("已选 " + checked + " / " + online + " 台在线设备") : "没有在线设备";
    var confirmBtn = document.getElementById("storeInstallConfirm");
    if (confirmBtn) confirmBtn.disabled = checked === 0;
  }

  function renderInstallPanel(app) {
    if (!installPanel || !installList || !app) return;
    hideUninstallPanel();
    installPanel.classList.remove("hidden");
    if (installResult) { installResult.classList.add("hidden"); installResult.textContent = ""; }
    var devices = liveDevices && liveDevices.length ? liveDevices : (liveErrors || []);
    if (!devices.length) {
      installList.innerHTML = '<div class="muted">尚未读取到设备列表，请先点击右上角“刷新”读取在线设备。</div>';
      var hintEmpty = document.getElementById("storeInstallHint");
      if (hintEmpty) hintEmpty.textContent = "没有可用设备";
      var confirmEmpty = document.getElementById("storeInstallConfirm");
      if (confirmEmpty) confirmEmpty.disabled = true;
      return;
    }
    installList.innerHTML = devices.map(function (d) {
      var online = !!d.ok;
      var reason = online ? "" : (d.error || "离线或读取失败");
      var sub = online
        ? ((d.manager || "在线") + (d.count !== undefined && d.count !== null ? " · " + d.count + " 个应用" : ""))
        : ("不可用：" + reason);
      return '<label class="store-check-item' + (online ? "" : " offline") + '">' +
        '<input type="checkbox" data-store-install-device value="' + escHtml(d.device_id || "") + '"' + (online ? " checked" : " disabled") + '>' +
        '<span class="dev-meta"><span class="dev-name">' + escHtml(d.device_name || d.device_id || "未知设备") + '</span>' +
        '<span class="dev-sub">' + escHtml(sub) + '</span></span></label>';
    }).join("");
    updateInstallSelectionHint();
    installPanel.scrollIntoView({behavior: "smooth", block: "nearest"});
  }

  function renderUninstallPanel(app) {
    if (!uninstallPanel || !uninstallList || !app) return;
    hideInstallPanel();
    uninstallPanel.classList.remove("hidden");
    if (uninstallResult) { uninstallResult.classList.add("hidden"); uninstallResult.textContent = ""; }
    var installed = (app.installedOn || []).slice();
    var hint = document.getElementById("storeUninstallHint");
    var confirmBtn = document.getElementById("storeUninstallConfirm");
    if (!installed.length) {
      uninstallList.innerHTML = '<div class="muted">当前没有设备安装“' + escHtml(app.title) + '”。</div>';
      if (hint) hint.textContent = "无可卸载设备";
      if (confirmBtn) confirmBtn.disabled = true;
      return;
    }
    uninstallList.innerHTML = installed.map(function (m, idx) {
      return '<label class="store-check-item">' +
        '<input type="checkbox" data-store-uninstall-device data-idx="' + idx + '" checked>' +
        '<span class="dev-meta"><span class="dev-name">' + escHtml(m.device_name || m.device_id) + '</span>' +
        '<span class="dev-sub">' + escHtml(m.pkg_name || app.name) + (m.version ? " · v" + m.version : "") + '</span></span></label>';
    }).join("");
    if (hint) hint.textContent = "已安装于 " + installed.length + " 台设备";
    if (confirmBtn) confirmBtn.disabled = false;
    uninstallPanel.scrollIntoView({behavior: "smooth", block: "nearest"});
  }

  async function confirmStoreInstall() {
    if (!activeApp) return;
    if (!installList) return;
    var checked = Array.prototype.slice.call(installList.querySelectorAll("input[data-store-install-device]:checked")).map(function (el) {
      return el.value;
    }).filter(Boolean);
    if (!checked.length) { notify("请至少勾选一台在线设备"); return; }
    var btn = document.getElementById("storeInstallConfirm");
    if (btn) { btn.disabled = true; btn.textContent = "安装中..."; }
    if (installResult) {
      installResult.classList.remove("hidden");
      installResult.textContent = "正在按设备固件版本与架构解析 OpenWRT 软件源并下载安装包...\n请稍候，安装完成后会自动刷新设备应用列表。";
    }
    var app = activeApp;
    var aliases = app.curated ? (CURATED_ALIASES[app.name] || [app.name]) : [app.name];
    var names = [app.name];
    aliases.forEach(function (n) { if (n && names.indexOf(n) === -1) names.push(n); });
    try {
      if (typeof window.api !== "function") throw new Error("管理端接口不可用");
      var payload = await window.api("/api/packages/store-install", {
        method: "POST",
        body: JSON.stringify({
          name: app.name,
          aliases: names,
          feed: app.feed || "",
          feeds: app.feedsCsv || "",
          device_ids: checked
        })
      });
      var results = payload.results || [];
      var deviceNames = {};
      liveDevices.forEach(function (d) { deviceNames[d.device_id] = d.device_name || d.device_id; });
      var lines = ["安装完成：成功 " + (payload.success || 0) + " 台，失败 " + (payload.failed || 0) + " 台"];
      results.forEach(function (r) {
        var label = r.name || deviceNames[r.device_id] || r.device_id || "设备";
        if (r.ok) {
          var res = r.result || {};
          lines.push("[成功] " + label + "：" + (res.manager || "opkg/apk") + " 已安装 " + (res.package || res.filename || app.name));
          if (res.output) lines.push(String(res.output).slice(0, 800));
        } else {
          lines.push("[失败] " + label + "：" + (r.error || "未知错误"));
        }
      });
      if (installResult) installResult.textContent = lines.join("\n");
      notify("安装完成：成功 " + (payload.success || 0) + " 台，失败 " + (payload.failed || 0) + " 台", (payload.failed || 0) === 0);
      if (typeof window.loadPackages === "function") await window.loadPackages();
    } catch (err) {
      if (installResult) installResult.textContent = "安装失败：" + (err && err.message ? err.message : err);
      notify("安装失败：" + (err && err.message ? err.message : err));
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "一键安装到所选设备"; }
      updateInstallSelectionHint();
    }
  }

  async function confirmStoreUninstall() {
    if (!activeApp || !uninstallList) return;
    var installed = activeApp.installedOn || [];
    var picks = Array.prototype.slice.call(uninstallList.querySelectorAll("input[data-store-uninstall-device]:checked")).map(function (el) {
      return installed[Number(el.getAttribute("data-idx"))];
    }).filter(function (m) { return m && m.device_id && m.pkg_name; });
    if (!picks.length) { notify("请至少勾选一台设备"); return; }
    var btn = document.getElementById("storeUninstallConfirm");
    if (btn) { btn.disabled = true; btn.textContent = "卸载中..."; }
    if (uninstallResult) {
      uninstallResult.classList.remove("hidden");
      uninstallResult.textContent = "正在卸载 " + activeApp.title + " ...";
    }
    var lines = [];
    var okCount = 0, failCount = 0;
    for (var i = 0; i < picks.length; i++) {
      var m = picks[i];
      var label = m.device_name || m.device_id;
      try {
        if (typeof window.api !== "function") throw new Error("管理端接口不可用");
        await window.api("/api/packages/uninstall", {
          method: "POST",
          body: JSON.stringify({device_id: m.device_id, name: m.pkg_name})
        });
        okCount++;
        lines.push("[成功] " + label + "：已卸载 " + m.pkg_name);
      } catch (err) {
        failCount++;
        lines.push("[失败] " + label + "：" + (err && err.message ? err.message : err));
      }
    }
    if (uninstallResult) uninstallResult.textContent = ["卸载完成：成功 " + okCount + " 台，失败 " + failCount + " 台"].concat(lines).join("\n");
    notify("卸载完成：成功 " + okCount + " 台，失败 " + failCount + " 台", failCount === 0);
    try {
      if (typeof window.loadPackages === "function") await window.loadPackages();
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "确认卸载所选设备"; }
    }
  }

  function renderDrawer(app) {
    document.getElementById("storeDetailIcon").src = app.icon;
    document.getElementById("storeDetailIcon").alt = app.title;
    document.getElementById("storeDetailTitle").textContent = app.title;
    var sub = app.curated
      ? (app.category + " · " + systemLabel(app) + " · 评分 " + app.rating)
      : (app.category + " · " + app.feed + " · v" + app.version);
    document.getElementById("storeDetailSub").textContent = sub;
    var statusEl = document.getElementById("storeDetailStatus");
    statusEl.className = "status-pill " + (app.status === "available" ? "" : app.status);
    statusEl.textContent = statusText(app.status);
    document.getElementById("storeDetailDesc").textContent = app.desc || "暂无描述";
    document.getElementById("storeDetailVersion").textContent = app.version || "-";
    document.getElementById("storeDetailSize").textContent = app.curated
      ? app.size
      : (app.size ? app.size + "（安装后体积，25.12 索引）" : "跨版本索引未提供");
    var devText;
    if (app.installedOn && app.installedOn.length) {
      devText = app.installedOn.map(function (m) { return m.device_name || m.device_id; }).join("、");
    } else {
      devText = app.curated ? (app.devices || "未安装") : ("未安装 · 目标架构 " + app.arch);
    }
    document.getElementById("storeDetailDevices").textContent = devText;
    document.getElementById("storeDetailSource").textContent = app.curated
      ? "Router软件商店 · 精选插件"
      : ("OpenWRT " + (app.sources && app.sources.length ? app.sources.join(" / ") : "官方索引"));

    var extra = document.getElementById("storeDetailExtra");
    if (extra) {
      if (app.curated) {
        extra.innerHTML = "";
      } else {
        var rows = [];
        rows.push('<span><b>覆盖源</b>：' + escHtml((app.sources || []).join("、") || "-") + '</span>');
        rows.push('<span><b>版本范围</b>：' + escHtml(app.firstVersion || "-") + ' — ' + escHtml(app.latestVersion || "-") + '（出现 ' + fmtNum(app.versionCount) + ' 个版本 / ' + fmtNum(app.seenCount) + ' 次）</span>');
        rows.push('<span><b>所属 Feed</b>：' + escHtml((app.feedsCsv || app.feed).replaceAll(";", " / ")) + '</span>');
        if (app.sourcePath) rows.push('<span><b>上游路径</b>：' + escHtml(app.sourcePath) + '</span>');
        if (app.url) rows.push('<span><b>项目主页</b>：<a href="' + escHtml(app.url) + '" target="_blank" rel="noopener noreferrer">' + escHtml(app.url) + '</a></span>');
        extra.innerHTML = rows.join("");
      }
    }

    var listBox = document.getElementById("storeDetailDeviceList");
    var sec = document.getElementById("storeDetailDevicesSection");
    if (listBox && sec) {
      if (app.installedOn && app.installedOn.length) {
        sec.classList.remove("hidden");
        listBox.innerHTML = app.installedOn.map(function (m) {
          return '<div class="store-device-row"><div class="dev-meta"><span class="dev-name">' + escHtml(m.device_name || m.device_id) + '</span>' +
            '<span class="dev-pkg">' + escHtml(m.pkg_name) + (m.version ? " · v" + escHtml(m.version) : "") + '</span></div>' +
            '<button class="btn danger" type="button" data-store-uninstall data-device-id="' + escHtml(m.device_id) + '" data-pkg-name="' + escHtml(m.pkg_name) + '" data-device-name="' + escHtml(m.device_name || m.device_id) + '">卸载</button></div>';
        }).join("");
      } else {
        sec.classList.add("hidden");
        listBox.innerHTML = "";
      }
    }

    var actionBtn = document.getElementById("storeDetailAction");
    if (actionBtn) {
      actionBtn.setAttribute("data-action", "install");
      actionBtn.textContent = "安装";
      actionBtn.disabled = false;
    }
    var cancelBtn = document.getElementById("storeDetailCancel");
    if (cancelBtn) {
      cancelBtn.textContent = "卸载";
    }
  }

  function openDrawer(app) {
    if (!app) return;
    activeApp = app;
    resetDevicePanels();
    renderDrawer(app);
    if (drawer) drawer.classList.add("open");
    if (backdrop) backdrop.classList.add("open");
  }

  function closeDrawer() {
    if (drawer) drawer.classList.remove("open");
    if (backdrop) backdrop.classList.remove("open");
  }

  function doAction(app, action) {
    if (!app) return;
    if (action === "install" || action === "update") {
      openDrawer(app);
      renderInstallPanel(app);
    } else if (action === "open") {
      openDrawer(app);
    } else {
      openDrawer(app);
    }
  }

  // 事件绑定
  root.querySelectorAll("[data-store-nav],[data-store-cat]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      if (btn.hasAttribute("data-store-cat")) {
        var cat = btn.getAttribute("data-store-cat");
        state.category = state.category === cat ? "" : cat;
        state.nav = "all";
        state.status = "all";
        state.query = "";
        if (searchInput) searchInput.value = "";
      } else {
        state.nav = btn.getAttribute("data-store-nav") || "home";
        state.category = "";
        if (state.nav === "home") {
          state.system = "all";
          state.status = "all";
          state.query = "";
          if (searchInput) searchInput.value = "";
        }
        if (state.nav === "installed" || state.nav === "update") state.status = "all";
      }
      applyFilter(true);
    });
  });

  root.querySelectorAll("[data-store-sys]").forEach(function (chip) {
    chip.addEventListener("click", function () {
      state.system = chip.getAttribute("data-store-sys") || "all";
      applyFilter(true);
    });
  });
  root.querySelectorAll("[data-store-status]").forEach(function (chip) {
    chip.addEventListener("click", function () {
      state.status = chip.getAttribute("data-store-status") || "all";
      if (state.status !== "all") state.nav = "all";
      applyFilter(true);
    });
  });
  if (searchInput) {
    searchInput.addEventListener("input", function () {
      state.query = searchInput.value.trim().toLowerCase();
      applyFilter(true);
    });
  }
  var refreshBtn = document.getElementById("storeRefreshBtn");
  if (refreshBtn) {
    refreshBtn.addEventListener("click", function () {
      if (typeof window.loadPackages === "function") {
        window.loadPackages().catch(function (err) { notify("刷新失败：" + err.message); });
      } else {
        notify("管理端接口尚未就绪");
      }
    });
  }
  var uploadBtn = document.getElementById("storeUploadBtn");
  if (uploadBtn) uploadBtn.addEventListener("click", openUploadPanel);
  var uploadDialog = document.getElementById("storeUploadDialog");
  var uploadClose = document.getElementById("storeUploadClose");
  if (uploadClose && uploadDialog) {
    uploadClose.addEventListener("click", function () {
      if (typeof uploadDialog.close === "function") uploadDialog.close();
      else uploadDialog.removeAttribute("open");
    });
  }
  if (uploadDialog) {
    uploadDialog.addEventListener("click", function (ev) {
      if (ev.target === uploadDialog) {
        if (typeof uploadDialog.close === "function") uploadDialog.close();
        else uploadDialog.removeAttribute("open");
      }
    });
  }
  root.querySelectorAll("[data-store-open-upload]").forEach(function (el) {
    el.addEventListener("click", openUploadPanel);
  });
  if (pagePrev) pagePrev.addEventListener("click", function () { if (state.page > 1) { state.page--; applyFilter(false); } });
  if (pageNext) pageNext.addEventListener("click", function () { state.page++; applyFilter(false); });

  if (grid) {
    grid.addEventListener("click", function (ev) {
      var card = ev.target.closest(".app-card");
      if (!card) return;
      var app = allApps.filter(function (a) { return a.id === card.getAttribute("data-id"); })[0];
      if (!app) return;
      var btn = ev.target.closest("button[data-action]");
      if (btn) {
        ev.stopPropagation();
        doAction(app, btn.getAttribute("data-action"));
        return;
      }
      openDrawer(app);
    });
    grid.addEventListener("keydown", function (ev) {
      if (ev.key !== "Enter" && ev.key !== " ") return;
      var card = ev.target.closest(".app-card");
      if (!card) return;
      ev.preventDefault();
      var app = allApps.filter(function (a) { return a.id === card.getAttribute("data-id"); })[0];
      if (app) openDrawer(app);
    });
  }

  var detailAction = document.getElementById("storeDetailAction");
  if (detailAction) {
    detailAction.addEventListener("click", function () {
      if (!activeApp) return;
      renderInstallPanel(activeApp);
    });
  }
  var detailCancel = document.getElementById("storeDetailCancel");
  if (detailCancel) {
    detailCancel.addEventListener("click", function () {
      if (!activeApp) return;
      renderUninstallPanel(activeApp);
    });
  }
  if (installList) installList.addEventListener("change", updateInstallSelectionHint);
  var installConfirm = document.getElementById("storeInstallConfirm");
  if (installConfirm) installConfirm.addEventListener("click", confirmStoreInstall);
  var installCancel = document.getElementById("storeInstallCancel");
  if (installCancel) installCancel.addEventListener("click", hideInstallPanel);
  var uninstallConfirm = document.getElementById("storeUninstallConfirm");
  if (uninstallConfirm) uninstallConfirm.addEventListener("click", confirmStoreUninstall);
  var uninstallCancel = document.getElementById("storeUninstallCancel");
  if (uninstallCancel) uninstallCancel.addEventListener("click", hideUninstallPanel);
  var drawerClose = document.getElementById("storeDrawerClose");
  if (drawerClose) drawerClose.addEventListener("click", closeDrawer);
  if (backdrop) backdrop.addEventListener("click", closeDrawer);
  var deviceList = document.getElementById("storeDetailDeviceList");
  if (deviceList) {
    deviceList.addEventListener("click", function (ev) {
      var btn = ev.target.closest("button[data-store-uninstall]");
      if (!btn || !activeApp) return;
      var match = (activeApp.installedOn || []).filter(function (m) {
        return m.device_id === btn.getAttribute("data-device-id") && m.pkg_name === btn.getAttribute("data-pkg-name");
      })[0];
      if (match) uninstallMatch(activeApp, match, btn);
    });
  }
  document.addEventListener("keydown", function (ev) {
    if (ev.key === "Escape" && drawer && drawer.classList.contains("open")) closeDrawer();
  });

  // 供 app.js 调用
  window.OpmStore = {
    setLivePackages: setLivePackages,
    setLiveError: setLiveError,
    setLoading: setLoading,
    refresh: function () {
      if (typeof window.loadPackages === "function") return window.loadPackages();
    }
  };

  applyFilter(true);
})();