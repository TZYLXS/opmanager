from __future__ import annotations

import json
import logging
import os
import secrets
import socket
import sys
import time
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
)
from .installer import InstallError, install_router_plugin
from .monitor import Monitor
from .storage import Store, now_iso, redact

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

logger = logging.getLogger("openwrt-manager")


def setup_logging() -> Path:
    log_path = LOG_DIR / f"openwrt-manager-{datetime.now():%Y%m%d-%H%M%S}.log"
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

MONITOR = Monitor(CONFIG, STORE, ADAPTERS)

DANGEROUS_ACTIONS = {"reboot", "set_wifi", "wifi_reload", "mesh_pair"}
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/icon.png": ("icon.png", "image/png"),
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

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length <= 0:
            return {}
        if length > 1_048_576:
            raise ValueError("请求体超过 1 MiB")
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

        if path == "/api/health":
            self._json(200, {"ok": True, "version": __version__, "ts": now_iso()})
            return

        if path == "/api/config":
            self._json(200, {
                "app": "QWRT管理器",
                "version": __version__,
                "poll_interval_sec": CONFIG.get("poll_interval_sec"),
                "weak_rssi_dbm": CONFIG.get("weak_rssi_dbm"),
                "devices": [public_device_config(d) for d in CONFIG.get("devices", [])],
            })
            return

        if path == "/api/devices":
            self._json(200, {"devices": self._device_summaries()})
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

        self._json(404, {"ok": False, "error": f"未知路径: {path}"})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        query = self._query()

        try:
            body = self._read_json()
        except (json.JSONDecodeError, ValueError) as exc:
            self._json(400, {"ok": False, "error": f"无效 JSON: {exc}"})
            return

        parts = [p for p in path.split("/") if p]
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

    def _handle_install_plugin(self, device_id: str) -> None:
        started = datetime.now()
        device = next(
            (d for d in CONFIG.get("devices", []) if str(d.get("id", "")) == device_id),
            None,
        )
        if device is None:
            self._json(404, {"ok": False, "error": "设备不存在"})
            return

        username = str(device.get("username") or "root").strip() or "root"
        password = str(device.get("password") or "")
        if not password.strip():
            self._json(400, {
                "ok": False,
                "error": "请先在接入配置中填写并保存路由器密码（SSH 登录密码），再一键安装插件",
            })
            return
        host = gateway_host_from_base_url(str(device.get("base_url") or ""))
        if not host:
            self._json(400, {"ok": False, "error": "请先在接入配置中填写并保存路由器网关 IP"})
            return

        token = str(device.get("token") or "").strip()
        token_generated = False
        if not token:
            token = secrets.token_urlsafe(24)
            try:
                update_device_env({token_env_name(device_id): token})
            except Exception as exc:  # noqa: BLE001
                self._json(500, {"ok": False, "error": f"生成并保存 API Token 失败：{exc}"})
                return
            device["token"] = token
            os.environ[token_env_name(device_id)] = token
            token_generated = True

        audit_record = {
            "device_id": device_id,
            "action": "install_plugin",
            "params": {
                "username": username,
                "host": host,
                "token_generated": token_generated,
            },
            "source": "web",
            "status": "started",
        }
        try:
            result = install_router_plugin(host, username, password, token)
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
            self._json(200, {"ok": True, "result": result})
        except InstallError as exc:
            audit_record.update({
                "status": "failed",
                "code": exc.code,
                "error": str(exc),
                "duration_ms": int((datetime.now() - started).total_seconds() * 1000),
            })
            STORE.append("audit", audit_record)
            self._json(502, {
                "ok": False,
                "code": exc.code,
                "error": str(exc),
                "output": (exc.output or "")[-6000:],
            })
        except Exception as exc:  # noqa: BLE001
            audit_record.update({
                "status": "failed",
                "code": "error",
                "error": str(exc),
                "duration_ms": int((datetime.now() - started).total_seconds() * 1000),
            })
            STORE.append("audit", audit_record)
            self._json(500, {"ok": False, "code": "error", "error": str(exc)})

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
        try:
            if action == "backup":
                filename, content, _mime = adapter.backup_config()
                backup_info = STORE.write_backup(filename, content)
                result = {"backup": backup_info}
            else:
                result = adapter.perform(action, params)

            audit_record.update({
                "status": "success",
                "duration_ms": int((datetime.now() - started).total_seconds() * 1000),
                "result_summary": self._summarize_result(result),
            })
            STORE.append("audit", audit_record)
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
    logger.info("openwrt-manager %s 启动: http://%s:%s", __version__, host, port)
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
