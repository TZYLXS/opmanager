#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build merged OpenWrt store dataset (cross-source CSV + curated apps) for opmanager web."""
import csv
import json
import os
import re
import shutil

ROOT = r"D:\iot\openwrt-manager"
CSV_DIR = r"D:\iot\openwrt-store-csv"
CROSS = os.path.join(CSV_DIR, "cross")
WEB = os.path.join(ROOT, "nas-app", "web")
PREVIEW = os.path.join(ROOT, "store-preview", "store-preview.html")
ASSETS_SRC = os.path.join(ROOT, "store-preview", "store-preview-assets")
ASSETS_DST = os.path.join(WEB, "store-assets")
OUT_JS = os.path.join(WEB, "store-packages.js")

CATEGORIES = ["系统管理", "系统工具", "网络增强", "基础库", "远程控制", "基础组件", "多媒体", "界面主题", "安全隐私"]
FEEDS = ["base", "freifunk", "luci", "packages", "routing", "telephony", "video", "other"]
SOURCES = ["archive", "tuna", "pku"]


def section_of(source):
    parts = (source or "").split("/")
    return parts[2] if len(parts) >= 3 else "other"


def classify(feed, name, source):
    src = (source or "").lower()
    section = section_of(src)
    if feed == "luci":
        if name.startswith("luci-proto-"):
            return "网络增强"
        if name.startswith("luci-theme-"):
            return "界面主题"
        return "系统管理"
    if feed == "routing":
        return "网络增强"
    if feed == "telephony":
        return "远程控制"
    if feed == "video":
        return "多媒体"
    if feed == "freifunk":
        return "网络增强"
    if feed == "base":
        if any(k in section for k in ("kernel", "driver", "firmware", "modules")):
            return "基础组件"
        return "系统管理"
    if any(k in section for k in ("net", "proxy", "vpn", "firewall", "crypto")):
        return "网络增强"
    if any(k in section for k in ("lib", "libs")):
        return "基础库"
    if any(k in section for k in ("utils", "admin", "system", "management", "shell")):
        return "系统管理"
    if any(k in section for k in ("security", "privacy", "crypt")):
        return "安全隐私"
    return "系统工具"


def parse_curated():
    html = open(PREVIEW, encoding="utf-8").read()
    cards = re.findall(r'<article class="app-card".*?</article>', html, re.S)
    out = []
    for card in cards:
        def attr(n):
            m = re.search(r'data-' + n + r'="([^"]*)"', card)
            return m.group(1) if m else ""
        if not attr("name"):
            continue
        img = re.search(r'<img src="([^"]+)"', card)
        icon = os.path.basename(img.group(1)) if img else "icon-default.png"
        systems = [x for x in attr("systems").split() if x]
        system = attr("system") or "merlin"
        if "all" in systems:
            if "openwrt" not in systems: systems.append("openwrt")
            if "merlin" not in systems: systems.append("merlin")
        out.append({
            "name": attr("name") or attr("title"),
            "title": attr("title"),
            "icon": "/store-assets/" + icon,
            "statusDefault": attr("status") or "available",
            "version": attr("version") or "-",
            "rating": attr("rating") or "-",
            "size": attr("size") or "-",
            "devices": attr("devices") or "当前设备",
            "desc": attr("desc") or "",
            "category": attr("category") or "系统管理",
            "system": system,
            "systems": systems or [system],
        })
    return out


def main():
    os.makedirs(ASSETS_DST, exist_ok=True)
    for fn in os.listdir(ASSETS_SRC):
        if fn.startswith("icon-") and fn.endswith(".png"):
            shutil.copyfile(os.path.join(ASSETS_SRC, fn), os.path.join(ASSETS_DST, fn))
    curated = parse_curated()
    print("curated apps:", len(curated))

    # 25.12.6 安装后大小映射（跨源主表没有 size 字段）
    size_map = {}
    p25 = os.path.join(CSV_DIR, "packages.csv")
    if os.path.exists(p25):
        for r in csv.DictReader(open(p25, encoding="utf-8-sig")):
            try:
                kb = round(int(r.get("size_bytes") or 0) / 1024.0, 1)
            except Exception:
                kb = 0
            if kb:
                size_map[r["name"].lower()] = kb

    rows = list(csv.DictReader(open(os.path.join(CROSS, "packages_merged.csv"), encoding="utf-8-sig")))
    sec_set = set()
    norm = []
    for r in rows:
        name = (r.get("name") or "").strip()
        if not name:
            continue
        feeds_list = [x for x in (r.get("feeds") or "").split(";") if x]
        src_path = (r.get("latest_source_path") or "").strip()
        parts = src_path.split("/")
        feed = parts[1] if len(parts) >= 2 and parts[1] in FEEDS else (feeds_list[0] if feeds_list and feeds_list[0] in FEEDS else "other")
        sec = parts[2] if len(parts) >= 3 else "other"
        sec_set.add(sec)
        cat = classify(feed, name, src_path)
        norm.append((r, name, feed, sec, cat))

    sections = sorted(sec_set)
    sec_idx = {s: i for i, s in enumerate(sections)}
    feed_idx = {f: i for i, f in enumerate(FEEDS)}
    cat_idx = {c: i for i, c in enumerate(CATEGORIES)}
    descs = {}
    out_rows = []
    cat_counts = {c: 0 for c in CATEGORIES}
    for r, name, feed, sec, cat in norm:
        desc = re.sub(r"\s+", " ", (r.get("latest_description") or "")).strip()
        if len(desc) > 220:
            desc = desc[:219].rstrip() + "…"
        descs[name] = desc
        srcs = [x for x in (r.get("sources") or "").split(";") if x]
        mask = 0
        for s in srcs:
            if s in SOURCES:
                mask |= 1 << SOURCES.index(s)
        try:
            vc = int(r.get("version_count") or 0)
        except Exception:
            vc = 0
        try:
            seen = int(r.get("seen_count") or 0)
        except Exception:
            seen = 0
        kb = size_map.get(name.lower(), 0)
        out_rows.append([
            name,
            (r.get("latest_pkg_version") or "").strip(),
            feed_idx.get(feed, len(FEEDS) - 1),
            cat_idx[cat],
            sec_idx[sec],
            kb,
            mask,
            vc,
            (r.get("first_version") or "").strip(),
            (r.get("latest_version") or "").strip(),
            (r.get("feeds") or "").strip(),
            seen,
            (r.get("latest_source_path") or "").strip(),
            (r.get("latest_url") or "").strip(),
        ])
        cat_counts[cat] += 1
    out_rows.sort(key=lambda x: (x[3], x[0].lower()))
    print("merged rows:", len(out_rows), "sections:", len(sections))
    print("category counts (cross only):", cat_counts)

    summary = {}
    for r in csv.DictReader(open(os.path.join(CROSS, "summary.csv"), encoding="utf-8-sig")):
        if r.get("source") and r["source"] != "ALL":
            summary[r["source"]] = {
                "version_count": int(r.get("version_count") or 0),
                "unique_packages": int(r.get("unique_packages") or 0),
                "total_seen": int(r.get("total_seen") or 0),
            }
    data = {
        "meta": {
            "version": "cross-merged",
            "release_range": "19.07.0 — 25.12.6",
            "arch": "aarch64_cortex-a53",
            "total": len(out_rows),
            "source_count": 3,
            "sources": SOURCES,
            "source_stats": summary,
        },
        "categories": CATEGORIES,
        "feeds": FEEDS,
        "sections": sections,
        "descs": descs,
        "rows": out_rows,
        "curated": curated,
    }
    js = "window.OPENWRT_STORE_DATA = " + json.dumps(data, ensure_ascii=False, separators=(",", ":")) + ";\n"
    open(OUT_JS, "w", encoding="utf-8").write(js)
    print("wrote", OUT_JS, os.path.getsize(OUT_JS), "bytes")


if __name__ == "__main__":
    main()