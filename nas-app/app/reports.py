from __future__ import annotations

import html
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .config import DATA_DIR
from .storage import now_iso

TRAFFIC_DIR = DATA_DIR / "traffic"
REPORTS_DIR = DATA_DIR / "reports"


def _safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", str(value or "")).strip("-") or "device"


def _week_key(epoch: float | None = None) -> str:
    dt = datetime.fromtimestamp(epoch if epoch is not None else time.time()).astimezone()
    monday = dt - timedelta(days=dt.weekday())
    return monday.strftime("%Y-%m-%d")


def _fmt_bytes(value: Any) -> str:
    try:
        num = float(value or 0)
    except (TypeError, ValueError):
        num = 0.0
    units = ["B", "KB", "MB", "GB", "TB"]
    idx = 0
    while num >= 1024 and idx < len(units) - 1:
        num /= 1024
        idx += 1
    if idx == 0:
        return f"{int(num)} B"
    digits = 0 if num >= 100 else (1 if num >= 10 else 2)
    return f"{num:.{digits}f} {units[idx]}"


def _fmt_duration(seconds: Any) -> str:
    try:
        total = max(0, int(float(seconds or 0)))
    except (TypeError, ValueError):
        total = 0
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}天")
    if hours or days:
        parts.append(f"{hours}小时")
    if minutes or days or hours:
        parts.append(f"{minutes}分")
    if not parts:
        parts.append(f"{secs}秒")
    return "".join(parts)


class TrafficReportManager:
    """按周累积终端流量与在线时长，并生成保留 48 小时的 HTML 周报。"""

    def __init__(self, retention_hours: int = 48):
        self.retention_sec = max(1, int(retention_hours)) * 3600
        self._lock = threading.RLock()
        TRAFFIC_DIR.mkdir(parents=True, exist_ok=True)
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        self.cleanup_reports()

    # ---------- 存储 ----------
    def _traffic_path(self, device_id: str) -> Path:
        return TRAFFIC_DIR / f"weekly-{_safe_name(device_id)}.json"

    def _load(self, device_id: str) -> dict[str, Any]:
        path = self._traffic_path(device_id)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("clients", {})
                return data
        except (OSError, json.JSONDecodeError):
            pass
        return {
            "device_id": device_id,
            "week_start": _week_key(),
            "updated_at": now_iso(),
            "plugin_week_start": None,
            "plugin_updated_at": None,
            "plugin_now": None,
            "last_poll_epoch": None,
            "clients": {},
        }

    def _save(self, device_id: str, doc: dict[str, Any]) -> None:
        TRAFFIC_DIR.mkdir(parents=True, exist_ok=True)
        path = self._traffic_path(device_id)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)

    # ---------- 采集累积 ----------
    def sync_plugin_traffic(self, device_id: str, plugin_state: dict[str, Any]) -> None:
        """NAS 重启/重连时读取路由器 /tmp 流量文件，对齐插件时间与周起始。"""
        if not isinstance(plugin_state, dict):
            return
        with self._lock:
            doc = self._load(device_id)
            changed = False
            for key in ("week_start", "updated_at", "now"):
                if plugin_state.get(key) is not None:
                    target = "plugin_week_start" if key == "week_start" else ("plugin_updated_at" if key == "updated_at" else "plugin_now")
                    if doc.get(target) != plugin_state.get(key):
                        doc[target] = plugin_state.get(key)
                        changed = True
            if changed:
                doc["updated_at"] = now_iso()
                self._save(device_id, doc)

    def record_poll(self, device_id: str, data: dict[str, Any], device_name: str = "",
                    plugin_traffic: dict[str, Any] | None = None) -> None:
        if not isinstance(data, dict):
            return
        now = time.time()
        current_week = _week_key(now)
        with self._lock:
            doc = self._load(device_id)
            device_name = device_name or str((data.get("device") or {}).get("name") or device_id)
            if plugin_traffic:
                if plugin_traffic.get("week_start") is not None:
                    doc["plugin_week_start"] = plugin_traffic.get("week_start")
                if plugin_traffic.get("updated_at") is not None:
                    doc["plugin_updated_at"] = plugin_traffic.get("updated_at")
                if plugin_traffic.get("now") is not None:
                    doc["plugin_now"] = plugin_traffic.get("now")

            # 跨周：先把上一周生成周报归档，再开启新一周统计。
            if doc.get("week_start") and doc.get("week_start") != current_week:
                if doc.get("clients"):
                    try:
                        self._create_report_locked(device_id, device_name, doc, auto=True)
                    except Exception:
                        pass
                doc = {
                    "device_id": device_id,
                    "week_start": current_week,
                    "updated_at": now_iso(),
                    "plugin_week_start": doc.get("plugin_week_start"),
                    "plugin_updated_at": doc.get("plugin_updated_at"),
                    "plugin_now": doc.get("plugin_now"),
                    "last_poll_epoch": doc.get("last_poll_epoch"),
                    "clients": {},
                }

            last_poll = doc.get("last_poll_epoch")
            elapsed = 0.0
            if isinstance(last_poll, (int, float)):
                elapsed = max(0.0, min(float(now - last_poll), 15.0))
            plugin_week_start = doc.get("plugin_week_start")
            clients = data.get("clients") or []
            seen_macs = set()
            clients_map = doc.setdefault("clients", {})
            for client in clients:
                if not isinstance(client, dict) or client.get("online", True) is False:
                    continue
                mac = str(client.get("mac") or client.get("ip") or "").strip().upper()
                if not mac:
                    continue
                seen_macs.add(mac)
                entry = clients_map.setdefault(mac, {
                    "mac": mac, "name": "", "ip": "", "connection": "",
                    "wired": False, "rx_bytes": 0, "tx_bytes": 0,
                    "online_seconds": 0.0,
                    "last_plugin_rx": 0, "last_plugin_tx": 0,
                    "last_seen": now_iso(), "online": True,
                })
                entry["name"] = str(client.get("name") or entry.get("name") or "")
                entry["ip"] = str(client.get("ip") or entry.get("ip") or "")
                entry["connection"] = str(client.get("connection") or entry.get("connection") or "")
                entry["wired"] = bool(client.get("wired"))
                entry["online"] = True
                entry["last_seen"] = now_iso()
                prev_rx = int(entry.get("last_plugin_rx") or 0)
                prev_tx = int(entry.get("last_plugin_tx") or 0)
                try:
                    cur_rx = int(client.get("rx_bytes") or 0)
                    cur_tx = int(client.get("tx_bytes") or 0)
                except (TypeError, ValueError):
                    cur_rx = cur_tx = 0
                # 插件周刷新后计数归零：本轮以当前值作为新周增量。
                if cur_rx >= prev_rx:
                    delta_rx = cur_rx - prev_rx
                else:
                    delta_rx = cur_rx
                if cur_tx >= prev_tx:
                    delta_tx = cur_tx - prev_tx
                else:
                    delta_tx = cur_tx
                entry["rx_bytes"] = int(entry.get("rx_bytes") or 0) + max(0, delta_rx)
                entry["tx_bytes"] = int(entry.get("tx_bytes") or 0) + max(0, delta_tx)
                entry["last_plugin_rx"] = cur_rx
                entry["last_plugin_tx"] = cur_tx
                if elapsed > 0:
                    entry["online_seconds"] = float(entry.get("online_seconds") or 0) + elapsed
            for mac, entry in clients_map.items():
                if mac not in seen_macs:
                    entry["online"] = False
            doc["device_name"] = device_name
            doc["last_poll_epoch"] = now
            doc["updated_at"] = now_iso()
            self._save(device_id, doc)
        self.cleanup_reports()

    # ---------- 周报生成 ----------
    def _create_report_locked(self, device_id: str, device_name: str, doc: dict[str, Any], auto: bool = False) -> dict[str, Any]:
        now = time.time()
        token = secrets.token_urlsafe(12).replace("-", "").replace("_", "")[:16]
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        filename = f"weekly-{_safe_name(device_id)}-{stamp}-{token}.html"
        week_start = str(doc.get("week_start") or _week_key())
        clients = []
        for entry in (doc.get("clients") or {}).values():
            if not isinstance(entry, dict):
                continue
            rx = int(entry.get("rx_bytes") or 0)
            tx = int(entry.get("tx_bytes") or 0)
            clients.append({
                "name": entry.get("name") or "未命名",
                "ip": entry.get("ip") or "-",
                "mac": entry.get("mac") or "-",
                "connection": entry.get("connection") or "-",
                "rx_bytes": rx,
                "tx_bytes": tx,
                "total_bytes": rx + tx,
                "online_seconds": float(entry.get("online_seconds") or 0),
                "online": bool(entry.get("online", True)),
            })
        clients.sort(key=lambda c: (-c["total_bytes"], c["name"]))
        total_rx = sum(c["rx_bytes"] for c in clients)
        total_tx = sum(c["tx_bytes"] for c in clients)
        total_online = sum(c["online_seconds"] for c in clients)
        generated = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
        expires_epoch = now + self.retention_sec
        expires_iso = datetime.fromtimestamp(expires_epoch).astimezone().strftime("%Y-%m-%d %H:%M:%S")
        rows_html = []
        for c in clients:
            status = "在线" if c["online"] else "离线"
            rows_html.append(
                "<tr>"
                f"<td>{html.escape(c['name'])}</td>"
                f"<td>{html.escape(c['ip'])}</td>"
                f"<td>{html.escape(c['mac'])}</td>"
                f"<td>{html.escape(c['connection'])}</td>"
                f"<td>{_fmt_bytes(c['rx_bytes'])}</td>"
                f"<td>{_fmt_bytes(c['tx_bytes'])}</td>"
                f"<td><strong>{_fmt_bytes(c['total_bytes'])}</strong></td>"
                f"<td>{_fmt_duration(c['online_seconds'])}</td>"
                f"<td>{status}</td>"
                "</tr>"
            )
        if not rows_html:
            rows_html.append('<tr><td colspan="9" class="empty">本周暂无终端流量数据</td></tr>')
        html_doc = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>每周流量报告 - {html.escape(device_name)}</title>
<style>
*{{box-sizing:border-box}} body{{margin:0;padding:20px;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif;background:#f5f7fb;color:#1b2430}}
.wrap{{max-width:1080px;margin:0 auto}} .card{{background:#fff;border:1px solid #dfe6ee;border-radius:12px;padding:18px;margin-bottom:16px}}
h1{{font-size:22px;margin:0 0 8px}} .meta{{color:#5d6b7d;font-size:13px;line-height:1.8}}
.stats{{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-top:12px}}
.stat{{background:#f2f7ff;border-radius:8px;padding:12px}} .stat .label{{font-size:12px;color:#5d6b7d}} .stat .value{{font-size:20px;font-weight:700;margin-top:4px}}
.table-wrap{{overflow-x:auto}} table{{width:100%;border-collapse:collapse;font-size:13px;min-width:820px}}
th,td{{padding:9px 10px;border-bottom:1px solid #e8eef5;text-align:left;white-space:nowrap}} th{{background:#f7f9fc;color:#475569;font-weight:600}}
.empty{{text-align:center;color:#64748b;padding:24px}} .foot{{font-size:12px;color:#7a8798;margin-top:10px}}
</style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <h1>{html.escape(device_name)} · 每周流量报告</h1>
    <div class="meta">统计周起始：{html.escape(week_start)}（周一） · 生成时间：{html.escape(generated)}<br>
    报告有效期：48 小时（至 {html.escape(expires_iso)}） · 自动生成：{'是' if auto else '否'}</div>
    <div class="stats">
      <div class="stat"><div class="label">终端数量</div><div class="value">{len(clients)}</div></div>
      <div class="stat"><div class="label">总流量</div><div class="value">{_fmt_bytes(total_rx + total_tx)}</div></div>
      <div class="stat"><div class="label">下行合计</div><div class="value">{_fmt_bytes(total_rx)}</div></div>
      <div class="stat"><div class="label">上行合计</div><div class="value">{_fmt_bytes(total_tx)}</div></div>
      <div class="stat"><div class="label">终端在线时长合计</div><div class="value">{_fmt_duration(total_online)}</div></div>
    </div>
  </div>
  <div class="card">
    <div class="table-wrap">
      <table>
        <thead><tr><th>名称</th><th>IP</th><th>MAC</th><th>接入方式</th><th>下行</th><th>上行</th><th>总流量</th><th>在线时长</th><th>状态</th></tr></thead>
        <tbody>{''.join(rows_html)}</tbody>
      </table>
    </div>
    <p class="foot">统计说明：周统计周期为自然周（周一 00:00 起）；在线时长按 NAS 巡检在线状态累计，单次间隔最多计 15 秒；NAS 离线期间仅流量差额可补齐，在线时长可能偏小。</p>
  </div>
</div>
</body>
</html>
"""
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        report_path = REPORTS_DIR / filename
        report_path.write_text(html_doc, encoding="utf-8")
        meta = {
            "filename": filename,
            "device_id": device_id,
            "device_name": device_name,
            "week_start": week_start,
            "created_at": generated,
            "created_epoch": now,
            "expires_at": expires_iso,
            "expires_epoch": expires_epoch,
            "auto": auto,
            "client_count": len(clients),
            "total_rx_bytes": total_rx,
            "total_tx_bytes": total_tx,
            "total_bytes": total_rx + total_tx,
            "total_online_seconds": total_online,
        }
        (REPORTS_DIR / f"{filename}.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        meta["url_path"] = f"/reports/{filename}"
        return meta

    def generate_weekly_report(self, device_id: str, device_name: str = "") -> dict[str, Any]:
        with self._lock:
            doc = self._load(device_id)
            current_week = _week_key()
            if doc.get("week_start") != current_week and doc.get("clients"):
                # 跨周后先归档上一周，再从新周开始；当前周报包含新周数据（若为空也生成）
                old = doc
                try:
                    self._create_report_locked(device_id, device_name or device_id, old, auto=True)
                except Exception:
                    pass
                doc = {
                    "device_id": device_id,
                    "week_start": current_week,
                    "updated_at": now_iso(),
                    "plugin_week_start": old.get("plugin_week_start"),
                    "plugin_updated_at": old.get("plugin_updated_at"),
                    "plugin_now": old.get("plugin_now"),
                    "last_poll_epoch": old.get("last_poll_epoch"),
                    "clients": {},
                }
                self._save(device_id, doc)
            doc["device_name"] = device_name or doc.get("device_name") or device_id
            meta = self._create_report_locked(device_id, doc["device_name"], doc, auto=False)
            self._save(device_id, doc)
            self.cleanup_reports()
            return meta

    def cleanup_reports(self) -> int:
        removed = 0
        now = time.time()
        if not REPORTS_DIR.exists():
            return 0
        for meta_path in REPORTS_DIR.glob("*.html.json"):
            meta = None
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                pass
            filename = meta_path.name[:-len(".json")]
            expires = meta.get("expires_epoch") if isinstance(meta, dict) else None
            if not isinstance(expires, (int, float)):
                try:
                    expires = meta_path.stat().st_mtime + self.retention_sec
                except OSError:
                    continue
            if now >= float(expires):
                for path in (meta_path, REPORTS_DIR / filename):
                    try:
                        path.unlink(missing_ok=True)
                        removed += 1
                    except OSError:
                        pass
        return removed

    def list_reports(self) -> list[dict[str, Any]]:
        self.cleanup_reports()
        out: list[dict[str, Any]] = []
        for meta_path in REPORTS_DIR.glob("*.html.json"):
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(meta, dict):
                meta["url_path"] = f"/reports/{meta_path.name[:-5]}"
                out.append(meta)
        out.sort(key=lambda m: float(m.get("created_epoch") or 0), reverse=True)
        return out

    def get_report_file(self, filename: str) -> Path | None:
        if "/" in filename or "\\" in filename or ".." in filename or not filename.endswith(".html"):
            return None
        self.cleanup_reports()
        path = REPORTS_DIR / filename
        meta_path = REPORTS_DIR / f"{filename}.json"
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if time.time() >= float(meta.get("expires_epoch") or 0):
                self.cleanup_reports()
                return None
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            pass
        return path if path.exists() else None

    def stats_for_device(self, device_id: str) -> dict[str, Any]:
        with self._lock:
            doc = self._load(device_id)
        return {
            "week_start": doc.get("week_start"),
            "updated_at": doc.get("updated_at"),
            "plugin_week_start": doc.get("plugin_week_start"),
            "plugin_updated_at": doc.get("plugin_updated_at"),
            "client_count": len(doc.get("clients") or {}),
        }