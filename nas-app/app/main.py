from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import os
import re
import secrets
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import __version__
from .adapters import (
    AdapterError,
    AuthError,
    ProtocolPendingError,
    UnsupportedAction,
    create_adapter,
)
from .config import (
    LOG_DIR,
    WEB_DIR,
    gateway_host_from_base_url,
    load_config,
    normalize_base_url,
    password_env_name,
    public_device_config,
    token_env_name,
    update_device_env,
    update_device_record,
    update_config_settings,
    upsert_device_records,
)
from .installer import (
    InstallError,
    RepoPackageResolver,
    _package_path,
    install_router_plugin,
    parse_repo_spec,
)
from .monitor import Monitor
from .reports import TrafficReportManager
from .storage import Store, now_iso, redact

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

logger = logging.getLogger("opmanager")


def setup_logging() -> Path:
    log_path = LOG_DIR / f"opmanager-{datetime.now():%Y%m%d-%H%M%S}.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.FileHandler(log_path, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )
    return log_path


CONFIG = load_config()
STORE = Store()
ADAPTERS = {}
for device in CONFIG.get("devices", []):
    if device.get("enabled", True):
        ADAPTERS[str(device["id"])] = create_adapter(device)

REPORT_MANAGER = TrafficReportManager(int(CONFIG.get("report_retention_hours", 48)))
MONITOR = Monitor(CONFIG, STORE, ADAPTERS, REPORT_MANAGER)

DANGEROUS_ACTIONS = {"reboot", "set_wifi", "wifi_reload", "mesh_pair", "set_wan", "set_lan"}
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/icon.png": ("icon.png", "image/png"),
    "/qrcode.js": ("qrcode.js", "application/javascript; charset=utf-8"),
}


def default_device_id() -> str | None:
    if ADAPTERS:
        return next(iter(ADAPTERS))
    return None


class Handler(BaseHTTPRequestHandler):
    server_version = f"OpenWrtManager/{__version__}"

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        logger.info("%s - %s", self.address_string(), fmt % args)

    def _json(self, status: int, payload: dict | list) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self, max_bytes: int = 1_048_576) -> dict:
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length <= 0:
            return {}
        if length > max_bytes:
            raise ValueError(f"请求体超过 {max_bytes // (1024 * 1024)} MiB")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return data

    def _query(self) -> dict[str, str]:
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        return {k: v[0] for k, v in qs.items() if v}

    def _device_id(self, query: dict[str, str], body: dict | None = None) -> str | None:
        device_id = query.get("device_id")
        if body and body.get("device_id"):
            device_id = str(body["device_id"])
        device_id = device_id or default_device_id()
        if device_id and device_id not in ADAPTERS:
            return None
        return device_id

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        query = self._query()

        if path in STATIC_FILES:
            filename, mime = STATIC_FILES[path]
            self._serve_static(filename, mime)
            return

        if path.startswith("/reports/"):
            self._serve_report(path[len("/reports/"):])
            return

        if path == "/api/health":
            self._json(200, {"ok": True, "version": __version__, "ts": now_iso()})
            return

        if path == "/api/config":
            self._json(200, {
                "app": "QWRT管理器",
                "version": __version__,
                "poll_interval_sec": CONFIG.get("poll_interval_sec"),
                "weak_rssi_dbm": CONFIG.get("weak_rssi_dbm"),
                "update_repo": CONFIG.get("update_repo", ""),
                "report_retention_hours": CONFIG.get("report_retention_hours", 48),
                "devices": [public_device_config(d) for d in CONFIG.get("devices", [])],
            })
            return

        if path == "/api/devices":
            self._json(200, {"devices": self._device_summaries()})
            return

        if path == "/api/overview":
            self._json(200, self._aggregate_overview())
            return

        if path == "/api/state":
            device_id = self._device_id(query)
            if not device_id:
                self._json(404, {"ok": False, "error": "没有可用设备"})
                return
            snap = MONITOR.latest(device_id)
            if not snap:
                self._json(404, {"ok": False, "error": "尚未采集，请先手动巡检"})
                return
            self._json(200, snap)
            return

        if path == "/api/events":
            limit = int(query.get("limit", 100))
            self._json(200, {"events": STORE.recent_events(limit)})
            return

        if path == "/api/audit":
            limit = int(query.get("limit", 100))
            self._json(200, {"audit": list(reversed(STORE.tail("audit", limit)))})
            return

        if path == "/api/snapshots":
            limit = int(query.get("limit", 50))
            self._json(200, {"snapshots": list(reversed(STORE.tail("snapshots", limit)))})
            return

        if path == "/api/backups":
            self._json(200, {"backups": STORE.list_backups()})
            return

        if path == "/api/packages":
            device_id = self._device_id(query)
            if not device_id:
                self._json(404, {"ok": False, "error": "没有可用设备"})
                return
            adapter = ADAPTERS.get(device_id)
            if not adapter:
                self._json(404, {"ok": False, "error": "设备不存在或未启用"})
                return
            try:
                result = adapter.list_packages()
                self._json(200, {"ok": True, "device_id": device_id, **result})
            except AuthError as exc:
                self._json(401, {"ok": False, "code": "auth_error", "error": str(exc)})
            except AdapterError as exc:
                self._json(502, {"ok": False, "error": str(exc)})
            except Exception as exc:  # noqa: BLE001
                self._json(500, {"ok": False, "error": str(exc)})
            return

        if path == "/api/network":
            if query.get("device_id") == "__all__":
                self._json(400, {"ok": False, "error": "请先在顶部下拉菜单选择一台具体路由器"})
                return
            device_id = self._device_id(query)
            if not device_id:
                self._json(404, {"ok": False, "error": "没有可用设备，请先在接入菜单添加路由器"})
                return
            adapter = ADAPTERS.get(device_id)
            if not adapter:
                self._json(404, {"ok": False, "error": "设备不存在或未启用"})
                return
            if not hasattr(adapter, "get_network"):
                self._json(501, {"ok": False, "code": "unsupported", "error": "当前设备适配器不支持网络配置读取"})
                return
            try:
                result = adapter.get_network()
                self._json(200, {"ok": True, "device_id": device_id,
                                 "wan": result.get("wan") or {},
                                 "lan": result.get("lan") or {},
                                 "dns": result.get("dns") or {}})
            except AuthError as exc:
                self._json(401, {"ok": False, "code": "auth_error", "error": str(exc)})
            except AdapterError as exc:
                self._json(502, {"ok": False, "error": str(exc)})
            except Exception as exc:  # noqa: BLE001
                self._json(500, {"ok": False, "error": str(exc)})
            return

        if path == "/api/reports":
            base = self._report_public_base()
            items = []
            for meta in REPORT_MANAGER.list_reports():
                item = dict(meta)
                item["url"] = base + str(meta.get("url_path") or "")
                items.append(item)
            self._json(200, {
                "ok": True,
                "retention_hours": int(CONFIG.get("report_retention_hours", 48)),
                "reports": items,
            })
            return

        if path == "/api/reports/weekly":
            device_id = self._device_id(query)
            if not device_id:
                self._json(404, {"ok": False, "error": "请先选择一台具体路由器"})
                return
            device = next((d for d in CONFIG.get("devices", []) if str(d.get("id")) == device_id), None)
            if not device:
                self._json(404, {"ok": False, "error": "设备不存在"})
                return
            try:
                meta = REPORT_MANAGER.generate_weekly_report(device_id, str(device.get("name") or device_id))
                meta["url"] = self._report_public_base() + meta["url_path"]
                self._json(200, {"ok": True, "report": meta})
            except Exception as exc:  # noqa: BLE001
                self._json(500, {"ok": False, "error": f"生成周报失败：{exc}"})
            return

        self._json(404, {"ok": False, "error": f"未知路径: {path}"})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        query = self._query()

        try:
            max_body = 45 * 1024 * 1024 if path == "/api/packages/install-batch" else 1_048_576
            body = self._read_json(max_body)
        except (json.JSONDecodeError, ValueError) as exc:
            self._json(400, {"ok": False, "error": f"无效 JSON: {exc}"})
            return

        parts = [p for p in path.split("/") if p]
        if path == "/api/devices/batch":
            self._handle_batch_add(body)
            return
        if path == "/api/devices/batch-test":
            self._handle_batch_test(body)
            return
        if path == "/api/settings/update-repo":
            self._handle_update_repo(body)
            return
        if path == "/api/devices/install-plugin-batch":
            self._handle_batch_install(body)
            return
        if path == "/api/devices/update-plugin-batch":
            self._handle_update_plugin_batch(body)
            return
        if path == "/api/packages/install-batch":
            self._handle_package_install_batch(body)
            return
        if path == "/api/reports/weekly":
            self._handle_report_generate(body)
            return
        if path == "/api/poll-all":
            self._handle_poll_all()
            return
        # /api/devices/<id>/probe | connect
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "devices":
            device_id = parts[2]
            action = parts[3]
            adapter = ADAPTERS.get(device_id)
            if not adapter:
                self._json(404, {"ok": False, "error": "设备不存在或未启用"})
                return
            if action == "settings":
                self._handle_access_settings(device_id, body)
                return
            if action == "install-plugin":
                self._handle_install_plugin(device_id)
                return
            if action == "probe":
                self._json(200, {"ok": True, "probe": adapter.probe()})
                return
            if action == "connect":
                try:
                    if hasattr(adapter, "login"):
                        result = adapter.login()
                    else:
                        result = {"logged_in": True}
                    self._json(200, {"ok": True, "result": result})
                except ProtocolPendingError as exc:
                    self._json(501, {"ok": False, "code": "protocol_pending", "error": str(exc)})
                except AuthError as exc:
                    self._json(401, {"ok": False, "code": "auth_error", "error": str(exc)})
                except AdapterError as exc:
                    self._json(502, {"ok": False, "error": str(exc)})
                return

        if path == "/api/poll":
            device_id = self._device_id(query, body)
            if not device_id:
                self._json(404, {"ok": False, "error": "没有可用设备"})
                return
            try:
                snap = MONITOR.poll_now(device_id)
                self._json(200, {"ok": True, "snapshot": snap})
            except Exception as exc:
                self._json(502, {"ok": False, "error": str(exc), "error_type": exc.__class__.__name__})
            return

        if path == "/api/actions":
            self._handle_action(query, body)
            return

        self._json(404, {"ok": False, "error": f"未知路径: {path}"})

    def _install_plugin_result(self, device_id: str, package_selector=None,
                               audit_action: str = "install_plugin") -> tuple[int, dict]:
        started = datetime.now()
        device = next(
            (d for d in CONFIG.get("devices", []) if str(d.get("id", "")) == device_id),
            None,
        )
        if device is None:
            return 404, {"ok": False, "error": "设备不存在"}

        username = str(device.get("username") or "root").strip() or "root"
        password = str(device.get("password") or "")
        if not password.strip():
            return 400, {
                "ok": False,
                "error": "请先在接入配置中填写并保存路由器密码（SSH 登录密码），再一键安装插件",
            }
        host = gateway_host_from_base_url(str(device.get("base_url") or ""))
        if not host:
            return 400, {"ok": False, "error": "请先在接入配置中填写并保存路由器网关 IP"}

        token = str(device.get("token") or "").strip()
        token_generated = False
        if not token:
            token = secrets.token_urlsafe(24)
            try:
                update_device_env({token_env_name(device_id): token})
            except Exception as exc:  # noqa: BLE001
                return 500, {"ok": False, "error": f"生成并保存 API Token 失败：{exc}"}
            device["token"] = token
            os.environ[token_env_name(device_id)] = token
            token_generated = True

        audit_record = {
            "device_id": device_id,
            "action": audit_action,
            "params": {
                "username": username,
                "host": host,
                "token_generated": token_generated,
            },
            "source": "web",
            "status": "started",
        }
        MONITOR.pause(device_id)
        try:
            try:
                result = install_router_plugin(host, username, password, token, package_selector=package_selector)
                audit_record["params"].update({
                    "arch": result.get("arch"),
                    "package_manager": result.get("package_manager"),
                    "package": result.get("package"),
                    "package_version": result.get("package_version"),
                })

                verify_error: Exception | None = None
                for _attempt in range(3):
                    try:
                        ADAPTERS[device_id] = create_adapter(device)
                        snap = MONITOR.poll_now(device_id)
                        data = snap.get("data") or {}
                        result["verified"] = True
                        result["agent_version"] = (data.get("agent") or {}).get("version")
                        result["model"] = (data.get("device") or {}).get("model")
                        verify_error = None
                        break
                    except Exception as exc:  # noqa: BLE001
                        verify_error = exc
                        time.sleep(0.7)
                if verify_error is not None:
                    raise InstallError(
                        f"路由器插件已安装，但 NAS 巡检验证失败：{verify_error}",
                        code="verify_failed",
                        output=str(result.get("log") or ""),
                    )

                audit_record.update({
                    "status": "success",
                    "duration_ms": int((datetime.now() - started).total_seconds() * 1000),
                })
                STORE.append("audit", audit_record)
                return 200, {"ok": True, "result": result}
            except InstallError as exc:
                audit_record.update({
                    "status": "failed",
                    "code": exc.code,
                    "error": str(exc),
                    "duration_ms": int((datetime.now() - started).total_seconds() * 1000),
                })
                STORE.append("audit", audit_record)
                return 502, {
                    "ok": False,
                    "code": exc.code,
                    "error": str(exc),
                    "output": (exc.output or "")[-6000:],
                }
            except Exception as exc:  # noqa: BLE001
                audit_record.update({
                    "status": "failed",
                    "code": "error",
                    "error": str(exc),
                    "duration_ms": int((datetime.now() - started).total_seconds() * 1000),
                })
                STORE.append("audit", audit_record)
                return 500, {"ok": False, "code": "error", "error": str(exc)}
        finally:
            MONITOR.resume(device_id)

    def _handle_install_plugin(self, device_id: str) -> None:
        status, payload = self._install_plugin_result(device_id)
        self._json(status, payload)

    def _handle_batch_install(self, body: dict, package_selector=None,
                              audit_action: str = "batch_install_plugins",
                              extra_params: dict | None = None) -> None:
        wanted = body.get("device_ids")
        ids = [str(i) for i in wanted if str(i)] if isinstance(wanted, list) else []
        devices = CONFIG.get("devices", [])
        if ids:
            wanted_set = set(ids)
            targets = [
                d for d in devices
                if str(d.get("id", "")) in wanted_set and d.get("enabled", True)
            ]
        else:
            targets = [d for d in devices if d.get("enabled", True)]

        results: list[dict] = []
        for device in targets:
            device_id = str(device.get("id", ""))
            status, payload = self._install_plugin_result(
                device_id, package_selector=package_selector, audit_action=audit_action,
            )
            entry: dict[str, object] = {
                "device_id": device_id,
                "name": device.get("name") or device_id,
                "ok": bool(payload.get("ok")),
            }
            if payload.get("ok"):
                res = payload.get("result") or {}
                entry["result"] = {
                    k: res.get(k)
                    for k in ("arch", "package_manager", "package", "package_version",
                              "verified", "agent_version", "model")
                }
                entry["log"] = str(res.get("log") or "")[-3000:]
            else:
                entry["error"] = payload.get("error") or f"HTTP {status}"
                entry["code"] = payload.get("code")
                entry["output"] = (payload.get("output") or "")[-3000:]
            results.append(entry)

        success = sum(1 for r in results if r.get("ok"))
        failed = len(results) - success
        audit_params = {
            "device_ids": [r["device_id"] for r in results],
            "success": success,
            "failed": failed,
        }
        if extra_params:
            audit_params.update(extra_params)
        STORE.append("audit", {
            "device_id": "*",
            "action": audit_action,
            "params": audit_params,
            "source": "web",
            "status": "success" if results and failed == 0 else ("partial" if success else "failed"),
        })
        self._json(200, {
            "ok": True,
            "results": results,
            "success": success,
            "failed": failed,
        })

    def _handle_update_plugin_batch(self, body: dict) -> None:
        body = body or {}
        repo_raw = str(body.get("repo") or CONFIG.get("update_repo") or "").strip()
        try:
            repo = parse_repo_spec(repo_raw)
            resolver = RepoPackageResolver(repo)
            resolver._load_release()
        except InstallError as exc:
            self._json(502, {"ok": False, "code": exc.code, "error": str(exc)})
            return
        except Exception as exc:  # noqa: BLE001
            self._json(502, {"ok": False, "error": f"读取更新源失败：{exc}"})
            return
        def selector(arch: str, package_manager: str):
            try:
                pkg, version = resolver.get(arch, package_manager)
                return pkg, version, f"更新源 {repo} 已下载匹配插件包 {pkg.name}（版本 {version}）"
            except InstallError as exc:
                if exc.code in {"repo_download_failed", "repo_download_timeout", "repo_checksum_failed"}:
                    pkg, version = _package_path(arch, package_manager)
                    return pkg, version, (
                        f"更新源 {repo} 下载失败（{exc}），已回退使用 NAS 应用内置插件包 "
                        f"{pkg.name}（版本 {version}）"
                    )
                raise

        self._handle_batch_install(
            body,
            package_selector=selector,
            audit_action="update_plugin_batch",
            extra_params={"repo": repo},
        )

    def _handle_update_repo(self, body: dict) -> None:
        raw = str((body or {}).get("repo") or "").strip()
        try:
            repo = parse_repo_spec(raw)
        except InstallError as exc:
            self._json(400, {"ok": False, "error": str(exc)})
            return
        try:
            update_config_settings({"update_repo": repo})
        except Exception as exc:  # noqa: BLE001
            self._json(500, {"ok": False, "error": f"保存更新源失败：{exc}"})
            return
        CONFIG["update_repo"] = repo
        STORE.append("audit", {
            "device_id": "*",
            "action": "save_update_repo",
            "params": {"repo": repo},
            "source": "web",
            "status": "success",
        })
        self._json(200, {"ok": True, "repo": repo})

    def _handle_batch_test(self, body: dict) -> None:
        body = body or {}
        results: list[dict] = []
        for device in CONFIG.get("devices", []):
            if not device.get("enabled", True):
                continue
            device_id = str(device.get("id", ""))
            adapter = ADAPTERS.get(device_id)
            if not adapter:
                continue
            item: dict[str, object] = {
                "device_id": device_id,
                "name": device.get("name") or device_id,
                "gateway_ip": device.get("gateway_ip") or "",
            }
            try:
                probe = adapter.probe()
                item.update({"ok": True, "reachable": True, "service": probe.get("service"),
                             "version": probe.get("version"), "health": probe})
            except Exception as exc:  # noqa: BLE001
                item.update({"ok": False, "reachable": False, "error": str(exc)})
                results.append(item)
                continue
            if hasattr(adapter, "login"):
                try:
                    login = adapter.login()
                    item["token_ok"] = True
                    item["login"] = login
                except Exception as exc:  # noqa: BLE001
                    item["token_ok"] = False
                    item["auth_error"] = str(exc)
            results.append(item)

        # 可选：测试表单里刚填写的 IP 和连接密钥（不写入配置）。
        inline_ip = str(body.get("gateway_ip") or "").strip()
        if inline_ip:
            key = str(body.get("connection_key") or "").strip()
            inline: dict[str, object] = {"device_id": "__inline__", "name": inline_ip, "gateway_ip": inline_ip}
            try:
                base_url = normalize_base_url(inline_ip)
                temp = create_adapter({
                    "id": "__inline__", "name": inline_ip, "adapter": "openwrt",
                    "base_url": base_url, "username": "root", "password": key, "token": key,
                    "timeout_sec": 6,
                })
                probe = temp.probe()
                inline.update({"ok": True, "reachable": True, "service": probe.get("service"),
                               "version": probe.get("version")})
                if key:
                    try:
                        login = temp.login()
                        inline["token_ok"] = True
                        inline["login"] = login
                    except Exception as exc:  # noqa: BLE001
                        inline["token_ok"] = False
                        inline["auth_error"] = str(exc)
            except Exception as exc:  # noqa: BLE001
                inline.update({"ok": False, "reachable": False, "error": str(exc)})
            results.append(inline)

        self._json(200, {
            "ok": True,
            "results": results,
            "success": sum(1 for r in results if r.get("ok")),
            "failed": sum(1 for r in results if not r.get("ok")),
        })

    def _handle_report_generate(self, body: dict) -> None:
        device_id = str((body or {}).get("device_id") or "").strip() or default_device_id()
        if not device_id:
            self._json(404, {"ok": False, "error": "请先选择一台具体路由器"})
            return
        device = next((d for d in CONFIG.get("devices", []) if str(d.get("id")) == device_id), None)
        if not device:
            self._json(404, {"ok": False, "error": "设备不存在"})
            return
        try:
            meta = REPORT_MANAGER.generate_weekly_report(device_id, str(device.get("name") or device_id))
            meta["url"] = self._report_public_base() + meta["url_path"]
            self._json(200, {"ok": True, "report": meta})
        except Exception as exc:  # noqa: BLE001
            self._json(500, {"ok": False, "error": f"生成每周流量报告失败：{exc}"})

    def _handle_package_install_batch(self, body: dict) -> None:
        body = body or {}
        filename = os.path.basename(str(body.get("filename") or "").strip())
        if not filename:
            self._json(400, {"ok": False, "error": "缺少安装包文件名"})
            return
        ext = os.path.splitext(filename)[1].lower()
        if ext not in {".ipk", ".apk", ".opk"}:
            self._json(400, {"ok": False, "error": "仅支持 .ipk / .apk / .opk 安装包"})
            return
        try:
            data = base64.b64decode(str(body.get("content_base64") or ""), validate=True)
        except (binascii.Error, ValueError) as exc:
            self._json(400, {"ok": False, "error": f"安装包内容解码失败：{exc}"})
            return
        if not data:
            self._json(400, {"ok": False, "error": "安装包内容为空"})
            return
        if len(data) > 32 * 1024 * 1024:
            self._json(400, {"ok": False, "error": "安装包不能超过 32MB"})
            return
        digest = hashlib.sha256(data).hexdigest()
        wanted = body.get("device_ids")
        ids = [str(i) for i in wanted if str(i)] if isinstance(wanted, list) else []
        devices = CONFIG.get("devices", [])
        if ids:
            wanted_set = set(ids)
            targets = [d for d in devices if str(d.get("id", "")) in wanted_set and d.get("enabled", True)]
        else:
            self._json(400, {"ok": False, "error": "请至少勾选一台路由器"})
            return

        results: list[dict] = []
        for device in targets:
            device_id = str(device.get("id", ""))
            adapter = ADAPTERS.get(device_id)
            entry: dict[str, object] = {
                "device_id": device_id,
                "name": device.get("name") or device_id,
                "ok": False,
            }
            if not adapter or not hasattr(adapter, "install_package"):
                entry["error"] = "设备不存在、未启用或适配器不支持安装包下发"
                results.append(entry)
                continue
            MONITOR.pause(device_id)
            try:
                res = adapter.install_package(filename, data)
                entry.update({"ok": True, "result": res})
            except Exception as exc:  # noqa: BLE001
                entry["error"] = str(exc)
            finally:
                MONITOR.resume(device_id)
            results.append(entry)

        success = sum(1 for r in results if r.get("ok"))
        failed = len(results) - success
        STORE.append("audit", {
            "device_id": "*",
            "action": "batch_install_package",
            "params": {
                "filename": filename,
                "size": len(data),
                "sha256": digest,
                "device_ids": [r["device_id"] for r in results],
                "success": success,
                "failed": failed,
            },
            "source": "web",
            "status": "success" if results and failed == 0 else ("partial" if success else "failed"),
        })
        self._json(200, {
            "ok": True,
            "filename": filename,
            "size": len(data),
            "sha256": digest,
            "results": results,
            "success": success,
            "failed": failed,
        })

    def _report_public_base(self) -> str:
        configured = str(CONFIG.get("report_base_url") or "").strip().rstrip("/")
        if configured:
            return configured
        proto = str(self.headers.get("X-Forwarded-Proto") or "http").split(",")[0].strip() or "http"
        host = str(self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "").split(",")[0].strip()
        if not host:
            host = f"127.0.0.1:{CONFIG.get('port', 8891)}"
        hostname = host.split(":")[0]
        if hostname in {"127.0.0.1", "localhost", "::1"}:
            ip = self._detect_local_ip()
            if ip:
                host = f"{ip}:{CONFIG.get('port', 8891)}"
        return f"{proto}://{host}"

    @staticmethod
    def _detect_local_ip() -> str:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.connect(("10.255.255.255", 1))
                return sock.getsockname()[0]
            finally:
                sock.close()
        except OSError:
            pass
        try:
            return socket.gethostbyname(socket.gethostname())
        except OSError:
            return ""

    def _serve_report(self, filename: str) -> None:
        path = REPORT_MANAGER.get_report_file(filename)
        if not path:
            self._json(404, {"ok": False, "error": "报告不存在或已过期（保存 48 小时）"})
            return
        try:
            content = path.read_bytes()
        except OSError:
            self._json(404, {"ok": False, "error": "报告文件不可读"})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    @staticmethod
    def _parse_batch_device_line(line: str) -> dict | None:
        raw = line.strip()
        if not raw or raw.startswith("#"):
            return None
        if "|" in raw:
            parts = [p.strip() for p in raw.split("|")]
        elif "\t" in raw:
            parts = [p.strip() for p in raw.split("\t")]
        elif "," in raw:
            parts = [p.strip() for p in raw.split(",")]
        else:
            parts = raw.split()
        if len(parts) == 1:
            host = parts[0]
            return {
                "name": f"路由器-{host}",
                "gateway_ip": host,
                "username": "root",
                "password": "",
                "api_token": "",
            }
        while len(parts) < 5:
            parts.append("")
        return {
            "name": parts[0] or f"路由器-{parts[1]}",
            "gateway_ip": parts[1],
            "username": parts[2] or "root",
            "password": parts[3],
            "api_token": parts[4].strip(),
        }

    def _handle_batch_add(self, body: dict) -> None:
        entries: list[tuple[int, dict]] = []
        if isinstance(body.get("devices"), list):
            for idx, item in enumerate(body["devices"], start=1):
                if isinstance(item, dict):
                    entries.append((idx, {
                        k: str(item.get(k) or "")
                        for k in ("name", "gateway_ip", "username", "password", "api_token")
                    }))
        else:
            text = str(body.get("text") or "")
            for idx, line in enumerate(text.splitlines(), start=1):
                parsed = self._parse_batch_device_line(line)
                if parsed:
                    entries.append((idx, parsed))
        if not entries:
            self._json(400, {
                "ok": False,
                "error": "没有可添加的路由器，请按每行 名称|网关IP|用户名|密码|API Token 填写",
            })
            return

        existing_devices = list(CONFIG.get("devices", []))
        used_ids = {str(d.get("id", "")) for d in existing_devices}
        seen_urls: dict[str, dict] = {}
        results: list[dict] = []
        records: list[dict] = []
        env_updates: dict[str, str] = {}
        applied: list[tuple[str, dict]] = []

        for line_no, entry in entries:
            try:
                name = str(entry.get("name") or "").strip() or "路由器"
                gateway_ip = str(entry.get("gateway_ip") or "").strip()
                username = str(entry.get("username") or "root").strip() or "root"
                password = str(entry.get("password") or "")
                api_token = str(entry.get("api_token") or "").strip()
                if not gateway_ip:
                    raise ValueError("网关 IP 不能为空")
                if (len(name) > 64 or len(gateway_ip) > 255 or len(username) > 64
                        or len(password) > 256 or len(api_token) > 512):
                    raise ValueError("输入内容过长")
                if any(
                    ch in value
                    for value in (name, gateway_ip, username, password, api_token)
                    for ch in ("\r", "\n")
                ):
                    raise ValueError("输入内容不能包含换行")
                base_url = normalize_base_url(gateway_ip)

                existing = seen_urls.get(base_url)
                if existing is None:
                    existing = next(
                        (d for d in existing_devices if str(d.get("base_url") or "") == base_url),
                        None,
                    )
                if existing is not None:
                    device_id = str(existing.get("id", ""))
                    action = "updated"
                else:
                    host = gateway_host_from_base_url(base_url) or gateway_ip
                    slug = re.sub(r"[^a-zA-Z0-9]+", "-", host).strip("-").lower() or f"router-{line_no}"
                    base_id = f"router-{slug}"
                    device_id = base_id
                    suffix = 2
                    while device_id in used_ids:
                        device_id = f"{base_id}-{suffix}"
                        suffix += 1
                    action = "added"

                public_record: dict[str, object] = {
                    "id": device_id,
                    "name": name,
                    "adapter": "openwrt",
                    "base_url": base_url,
                    "username": username,
                    "enabled": True,
                    "note": (existing or {}).get("note", "批量添加"),
                }
                merged = dict(public_record)
                merged["password"] = password if password else str((existing or {}).get("password") or "")
                merged["token"] = api_token if api_token else str((existing or {}).get("token") or "")
                if password:
                    env_updates[password_env_name(device_id)] = password
                if api_token:
                    env_updates[token_env_name(device_id)] = api_token
                used_ids.add(device_id)
                seen_urls[base_url] = merged
                records.append(public_record)
                applied.append((device_id, merged))
                results.append({
                    "line": line_no,
                    "ok": True,
                    "action": action,
                    "id": device_id,
                    "name": name,
                    "gateway_ip": gateway_host_from_base_url(base_url) or gateway_ip,
                    "base_url": base_url,
                })
            except Exception as exc:  # noqa: BLE001
                results.append({
                    "line": line_no,
                    "ok": False,
                    "name": entry.get("name") or "",
                    "gateway_ip": entry.get("gateway_ip") or "",
                    "error": str(exc),
                })

        if not records:
            self._json(400, {"ok": False, "error": "批量添加失败", "results": results})
            return

        try:
            upsert_device_records(records)
            if env_updates:
                update_device_env(env_updates)
        except Exception as exc:  # noqa: BLE001
            self._json(500, {
                "ok": False,
                "error": f"保存批量设备配置失败：{exc}",
                "results": results,
            })
            return

        for device_id, record in applied:
            target = next(
                (d for d in CONFIG.get("devices", []) if str(d.get("id", "")) == device_id),
                None,
            )
            if target is None:
                target = {k: v for k, v in record.items() if k not in {"password", "token"}}
                target["password"] = record.get("password", "")
                target["token"] = record.get("token", "")
                CONFIG.setdefault("devices", []).append(target)
            else:
                target.update({k: v for k, v in record.items() if k not in {"password", "token"}})
                if record.get("password"):
                    target["password"] = record["password"]
                if record.get("token"):
                    target["token"] = record["token"]
            if record.get("password"):
                os.environ[password_env_name(device_id)] = str(record["password"])
            if record.get("token"):
                os.environ[token_env_name(device_id)] = str(record["token"])
            if target.get("enabled", True):
                try:
                    ADAPTERS[device_id] = create_adapter(target)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("创建设备适配器失败 %s: %s", device_id, exc)

        added = sum(1 for r in results if r.get("ok") and r.get("action") == "added")
        updated = sum(1 for r in results if r.get("ok") and r.get("action") == "updated")
        failed = sum(1 for r in results if not r.get("ok"))
        STORE.append("audit", {
            "device_id": "*",
            "action": "batch_add_devices",
            "params": {
                "added": added,
                "updated": updated,
                "failed": failed,
                "devices": [
                    {"id": r["id"], "name": r["name"], "gateway_ip": r["gateway_ip"]}
                    for r in results if r.get("ok")
                ],
            },
            "source": "web",
            "status": "success" if failed == 0 else "partial",
        })
        self._json(200, {
            "ok": True,
            "results": results,
            "added": added,
            "updated": updated,
            "failed": failed,
            "devices": self._device_summaries(),
        })

    def _poll_one(self, device_id: str, name: str) -> dict:
        try:
            snap = MONITOR.poll_now(device_id)
            return {
                "device_id": device_id,
                "name": name,
                "ok": True,
                "ts": snap.get("ts"),
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "device_id": device_id,
                "name": name,
                "ok": False,
                "error": str(exc),
            }

    def _handle_poll_all(self) -> None:
        targets = [
            (str(d.get("id", "")), str(d.get("name") or d.get("id", "")))
            for d in CONFIG.get("devices", [])
            if d.get("enabled", True)
            and str(d.get("id", "")) in ADAPTERS
            and not MONITOR.is_paused(str(d.get("id", "")))
        ]
        if not targets:
            self._json(200, {"ok": True, "results": []})
            return
        results: list[dict] = []
        with ThreadPoolExecutor(max_workers=min(8, len(targets))) as pool:
            futures = [pool.submit(self._poll_one, device_id, name) for device_id, name in targets]
            for future in futures:
                results.append(future.result())
        order = {device_id: idx for idx, (device_id, _name) in enumerate(targets)}
        results.sort(key=lambda item: order.get(str(item.get("device_id")), 999))
        self._json(200, {"ok": True, "results": results})

    def _aggregate_overview(self) -> dict:
        devices = CONFIG.get("devices", [])
        items: list[dict] = []
        online_count = error_count = never_count = disabled_count = 0
        cpu_vals: list[float] = []
        memory_used = memory_available = memory_total = 0.0
        conntrack_count = conntrack_max = 0
        clients_online = clients_total = 0
        wan_ok = wan_total = 0
        ppe_acc: dict[str, dict[str, float]] = {}

        for device in devices:
            device_id = str(device.get("id", ""))
            pub = public_device_config(device)
            item: dict[str, object] = {
                "id": device_id,
                "name": device.get("name") or device_id,
                "enabled": bool(device.get("enabled", True)),
                "base_url": pub.get("base_url"),
                "gateway_ip": pub.get("gateway_ip"),
                "has_password": pub.get("has_password"),
                "has_token": pub.get("has_token"),
            }
            if not item["enabled"]:
                item["last_status"] = "disabled"
                disabled_count += 1
                items.append(item)
                continue
            snap = MONITOR.latest(device_id)
            if not snap:
                item["last_status"] = "never_polled"
                never_count += 1
                items.append(item)
                continue
            item["last_ts"] = snap.get("ts")
            if not snap.get("ok"):
                item["last_status"] = "error"
                item["error"] = snap.get("error")
                error_count += 1
                items.append(item)
                continue

            data = snap.get("data") or {}
            system = data.get("system") or {}
            memory = system.get("memory") or {}
            conntrack = system.get("conntrack") or {}
            dev = data.get("device") or {}
            wan = data.get("wan") or {}
            clients = data.get("clients", []) or []
            ppe = (data.get("hnat") or {}).get("ppe") or []
            online = data.get("online", True) is not False
            online_clients = sum(1 for c in clients if c.get("online", True) is not False)
            ppe_items = [
                {
                    "id": p.get("id"),
                    "usage_pct": p.get("usage_pct"),
                    "bound": p.get("bound"),
                    "total": p.get("total"),
                }
                for p in ppe if isinstance(p, dict)
            ]
            item.update({
                "last_status": "online" if online else "offline",
                "online": online,
                "simulated": bool(data.get("simulated")),
                "model": dev.get("model"),
                "firmware": dev.get("firmware"),
                "cpu_usage_pct": system.get("cpu_usage_pct"),
                "memory_usage_pct": memory.get("usage_pct"),
                "memory_used": memory.get("used"),
                "memory_available": memory.get("available"),
                "memory_total": memory.get("total"),
                "conntrack_count": conntrack.get("count"),
                "conntrack_max": conntrack.get("max"),
                "clients_online": online_clients,
                "clients_total": len(clients),
                "wan_status": wan.get("status"),
                "wan_internet": wan.get("internet"),
                "ppe": ppe_items,
            })
            if online:
                online_count += 1
                cpu = system.get("cpu_usage_pct")
                if isinstance(cpu, (int, float)):
                    cpu_vals.append(float(cpu))
                for key in ("used", "available", "total"):
                    val = memory.get(key)
                    if isinstance(val, (int, float)):
                        if key == "used":
                            memory_used += float(val)
                        elif key == "available":
                            memory_available += float(val)
                        else:
                            memory_total += float(val)
                ct_count = conntrack.get("count")
                ct_max = conntrack.get("max")
                if isinstance(ct_count, (int, float)):
                    conntrack_count += int(ct_count)
                if isinstance(ct_max, (int, float)):
                    conntrack_max += int(ct_max)
                clients_online += online_clients
                clients_total += len(clients)
                if isinstance(wan.get("internet"), bool):
                    wan_total += 1
                    if wan["internet"]:
                        wan_ok += 1
                for p in ppe_items:
                    pid = f"PPE{p.get('id')}" if str(p.get("id", "")).isdigit() else str(p.get("id") or "PPE")
                    slot = ppe_acc.setdefault(pid, {"usage_sum": 0.0, "usage_n": 0.0, "bound": 0.0, "total": 0.0})
                    usage = p.get("usage_pct")
                    if isinstance(usage, (int, float)):
                        slot["usage_sum"] += float(usage)
                        slot["usage_n"] += 1.0
                    if isinstance(p.get("bound"), (int, float)):
                        slot["bound"] += float(p["bound"])
                    if isinstance(p.get("total"), (int, float)):
                        slot["total"] += float(p["total"])
            else:
                # 快照成功但插件标记 offline 时计入异常，避免汇总遗漏。
                error_count += 1
            items.append(item)

        ppe_list = [
            {
                "id": pid,
                "usage_pct": round(acc["usage_sum"] / acc["usage_n"], 1) if acc["usage_n"] else None,
                "bound": int(acc["bound"]) if acc["bound"] else 0,
                "total": int(acc["total"]) if acc["total"] else 0,
            }
            for pid, acc in sorted(ppe_acc.items())
        ]
        mem_pct = round(memory_used / memory_total * 100, 1) if memory_total else None
        ct_pct = round(conntrack_count / conntrack_max * 100, 1) if conntrack_max else None
        cpu_avg = round(sum(cpu_vals) / len(cpu_vals), 1) if cpu_vals else None
        return {
            "ok": True,
            "ts": now_iso(),
            "devices_total": len(devices),
            "devices_enabled": sum(1 for d in devices if d.get("enabled", True)),
            "online_count": online_count,
            "error_count": error_count,
            "never_count": never_count,
            "disabled_count": disabled_count,
            "cpu_usage_pct": cpu_avg,
            "memory_used": int(memory_used) if memory_used else 0,
            "memory_available": int(memory_available) if memory_available else 0,
            "memory_total": int(memory_total) if memory_total else 0,
            "memory_usage_pct": mem_pct,
            "conntrack_count": conntrack_count,
            "conntrack_max": conntrack_max,
            "conntrack_usage_pct": ct_pct,
            "clients_online": clients_online,
            "clients_total": clients_total,
            "wan_ok": wan_ok,
            "wan_total": wan_total,
            "ppe": ppe_list,
            "devices": items,
        }

    def _handle_access_settings(self, device_id: str, body: dict) -> None:
        username = str(body.get("username") or "").strip()
        gateway_ip = str(body.get("gateway_ip") or "").strip()
        password = "" if body.get("password") is None else str(body.get("password"))
        api_token = "" if body.get("api_token") is None else str(body.get("api_token")).strip()

        if not username:
            self._json(400, {"ok": False, "error": "用户名不能为空"})
            return
        if not gateway_ip:
            self._json(400, {"ok": False, "error": "路由器网关 IP 不能为空"})
            return
        if len(username) > 64 or len(gateway_ip) > 255 or len(password) > 256 or len(api_token) > 512:
            self._json(400, {"ok": False, "error": "输入内容过长"})
            return
        if any(ch in value for value in (username, gateway_ip, password, api_token) for ch in ("\r", "\n")):
            self._json(400, {"ok": False, "error": "输入内容不能包含换行"})
            return
        if password.strip() == "":
            password = ""

        try:
            base_url = normalize_base_url(gateway_ip)
        except ValueError as exc:
            self._json(400, {"ok": False, "error": str(exc)})
            return

        device = next(
            (d for d in CONFIG.get("devices", []) if str(d.get("id", "")) == device_id),
            None,
        )
        if device is None:
            self._json(404, {"ok": False, "error": "设备不存在"})
            return

        env_updates: dict[str, str] = {}
        if password:
            env_updates[password_env_name(device_id)] = password
        if api_token:
            env_updates[token_env_name(device_id)] = api_token
        try:
            update_device_record(device_id, {"username": username, "base_url": base_url})
            if env_updates:
                update_device_env(env_updates)
        except Exception as exc:  # noqa: BLE001
            self._json(500, {"ok": False, "error": f"保存接入配置失败：{exc}"})
            return

        device["username"] = username
        device["base_url"] = base_url
        if password:
            device["password"] = password
            os.environ[password_env_name(device_id)] = password
        if api_token:
            device["token"] = api_token
            os.environ[token_env_name(device_id)] = api_token

        if device.get("enabled", True):
            ADAPTERS[device_id] = create_adapter(device)

        poll_info: dict[str, object] = {"ok": False, "error": "设备未启用"}
        if device_id in ADAPTERS:
            try:
                snap = MONITOR.poll_now(device_id)
                poll_info = {
                    "ok": True,
                    "ts": snap.get("ts"),
                    "online": bool((snap.get("data") or {}).get("online", True)),
                }
            except Exception as exc:  # noqa: BLE001
                poll_info = {"ok": False, "error": str(exc)}

        STORE.append("audit", {
            "device_id": device_id,
            "action": "save_settings",
            "params": {
                "username": username,
                "gateway_ip": gateway_ip,
                "base_url": base_url,
                "password_changed": bool(password),
                "token_changed": bool(api_token),
            },
            "source": "web",
            "status": "success",
        })
        summary = next((d for d in self._device_summaries() if d.get("id") == device_id), None)
        self._json(200, {"ok": True, "device": summary, "poll": poll_info})

    def _handle_action(self, query: dict[str, str], body: dict) -> None:
        device_id = self._device_id(query, body)
        if not device_id:
            self._json(404, {"ok": False, "error": "没有可用设备"})
            return

        action = str(body.get("action", "")).strip()
        params = body.get("params") if isinstance(body.get("params"), dict) else {}
        confirm = bool(body.get("confirm"))

        if not action:
            self._json(400, {"ok": False, "error": "缺少 action"})
            return
        if action in DANGEROUS_ACTIONS and not confirm:
            self._json(400, {
                "ok": False,
                "code": "confirmation_required",
                "error": f"操作 {action} 需要二次确认",
            })
            return

        adapter = ADAPTERS[device_id]
        audit_record = {
            "device_id": device_id,
            "action": action,
            "params": redact(params),
            "confirm": confirm,
            "source": "web",
            "status": "started",
        }
        started = datetime.now()
        paused = False
        try:
            if action in {"set_wan", "set_lan"}:
                MONITOR.pause(device_id)
                paused = True
            if action == "backup":
                filename, content, _mime = adapter.backup_config()
                backup_info = STORE.write_backup(filename, content)
                result = {"backup": backup_info}
            else:
                result = adapter.perform(action, params)

            resume_delay = 0.0
            if action == "set_wan":
                resume_delay = 3.0
            elif action == "set_lan":
                resume_delay = 2.0
                if isinstance(result, dict) and result.get("lan_ip_changed"):
                    new_ip = str(result.get("ipaddr") or "").strip()
                    if new_ip:
                        raw_base = str(adapter.base_url or "")
                        parsed_base = urlparse(raw_base if "://" in raw_base else "http://" + raw_base)
                        port = parsed_base.port or 8898
                        new_base_url = normalize_base_url(f"{new_ip}:{port}")
                        try:
                            update_device_record(device_id, {"base_url": new_base_url})
                            device = next(
                                (d for d in CONFIG.get("devices", []) if str(d.get("id", "")) == device_id),
                                None,
                            )
                            if device is not None:
                                device["base_url"] = new_base_url
                            adapter.base_url = new_base_url
                            result["base_url"] = new_base_url
                            result["nas_note"] = f"已自动更新 NAS 中该设备的管理地址为 {new_base_url}"
                        except Exception as exc:  # noqa: BLE001
                            result["nas_note"] = f"未能自动更新 NAS 管理地址：{exc}"
                    resume_delay = 18.0

            audit_record.update({
                "status": "success",
                "duration_ms": int((datetime.now() - started).total_seconds() * 1000),
                "result_summary": self._summarize_result(result),
            })
            STORE.append("audit", audit_record)
            if paused and resume_delay > 0:
                timer = threading.Timer(resume_delay, MONITOR.resume, args=(device_id,))
                timer.daemon = True
                timer.start()
                paused = False
            elif paused:
                MONITOR.resume(device_id)
                paused = False
            self._json(200, {"ok": True, "result": result})
        except UnsupportedAction as exc:
            self._audit_failure(audit_record, started, "unsupported", str(exc), 501, self)
        except ProtocolPendingError as exc:
            self._audit_failure(audit_record, started, "protocol_pending", str(exc), 501, self)
        except AuthError as exc:
            self._audit_failure(audit_record, started, "auth_error", str(exc), 401, self)
        except AdapterError as exc:
            self._audit_failure(audit_record, started, "adapter_error", str(exc), 502, self)
        except Exception as exc:  # noqa: BLE001
            self._audit_failure(audit_record, started, "error", str(exc), 500, self)
        finally:
            if paused:
                MONITOR.resume(device_id)

    @staticmethod
    def _audit_failure(record: dict, started: datetime, code: str, message: str,
                       http_status: int, handler: "Handler") -> None:
        record.update({
            "status": "failed",
            "code": code,
            "error": message,
            "duration_ms": int((datetime.now() - started).total_seconds() * 1000),
        })
        STORE.append("audit", record)
        handler._json(http_status, {"ok": False, "code": code, "error": message})

    @staticmethod
    def _summarize_result(result: object) -> dict:
        if isinstance(result, dict):
            return {k: result[k] for k in list(result)[:12] if k not in {"content", "raw"}}
        return {"value": str(result)[:300]}

    def _device_summaries(self) -> list[dict]:
        result = []
        for device in CONFIG.get("devices", []):
            item = public_device_config(device)
            device_id = item["id"]
            snap = MONITOR.latest(device_id)
            item["enabled"] = bool(device.get("enabled", True))
            if not snap:
                item["last_status"] = "never_polled"
            elif snap.get("ok"):
                data = snap.get("data", {})
                item["last_status"] = "online"
                item["last_ts"] = snap.get("ts")
                item["simulated"] = bool(data.get("simulated"))
                item["model"] = (data.get("device") or {}).get("model")
                system = data.get("system") or {}
                item["firmware"] = (data.get("device") or {}).get("firmware")
                item["summary"] = {
                    "clients": len(data.get("clients", []) or []),
                    "agents": len((data.get("mesh") or {}).get("agents", []) or []),
                    "wan": (data.get("wan") or {}).get("status"),
                    "cpu_usage_pct": system.get("cpu_usage_pct"),
                    "memory_usage_pct": (system.get("memory") or {}).get("usage_pct"),
                    "conntrack": (system.get("conntrack") or {}).get("count"),
                }
            else:
                item["last_status"] = "error"
                item["last_ts"] = snap.get("ts")
                item["error"] = snap.get("error")
            result.append(item)
        return result

    def _serve_static(self, filename: str, mime: str) -> None:
        path = WEB_DIR / filename
        try:
            content = path.read_bytes()
        except FileNotFoundError:
            self._json(404, {"ok": False, "error": f"静态文件缺失: {filename}"})
            return
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(content)


def find_available_port(host: str, start_port: int, attempts: int = 10) -> int:
    for port in range(start_port, start_port + attempts):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((host, port))
            return port
        except OSError:
            continue
        finally:
            sock.close()
    raise RuntimeError(f"端口 {start_port}-{start_port + attempts - 1} 均被占用")


def main() -> int:
    log_path = setup_logging()
    host = str(CONFIG.get("host", "127.0.0.1"))
    port = find_available_port(host, int(CONFIG.get("port", 8891)))
    httpd = ThreadingHTTPServer((host, port), Handler)
    MONITOR.start()
    logger.info("opmanager %s 启动: http://%s:%s", __version__, host, port)
    logger.info("日志文件: %s", log_path)
    logger.info("已加载设备适配器: %s", ", ".join(ADAPTERS.keys()) or "(无)")
    print(f"\n  QWRT管理器 已启动: http://{host}:{port}\n  日志: {log_path}\n")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        logger.info("收到退出信号，正在停止...")
    finally:
        MONITOR.stop()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
