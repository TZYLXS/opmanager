from __future__ import annotations

import json
import re
import socket
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any

from ..config import token_env_name
from ..identify import identify_client
from ..storage import now_iso
from .base import AdapterError, AuthError, RouterAdapter, UnsupportedAction


class OpenWrtAdapter(RouterAdapter):
    """对接路由器端 openwrt-manager-agent（QWRT / OpenWRT 插件）。

    路由器插件监听 HTTP（默认 0.0.0.0:8898），除 /api/v1/health 外均需请求头
    X-Agent-Token（或 Authorization: Bearer <token>）。本适配器只使用 Python 标准库。
    """

    adapter_type = "openwrt"
    vendor = "OpenWrt / QWRT"

    def __init__(self, config: dict[str, Any]):
        super().__init__(config)
        self.token = str(config.get("token") or "")

    # ---------- HTTP 基础 ----------
    def _require_token(self) -> str:
        if not self.token:
            raise AuthError(
                "未配置路由器插件访问令牌：请在 NAS 应用数据目录 device.env 中设置 "
                f"{token_env_name(self.device_id)}=<路由器 /etc/config/openwrt_manager 中的 token>"
            )
        return self.token

    def _http(self, method: str, path: str, payload: dict[str, Any] | None = None,
              timeout: float | None = None, auth: bool = True,
              want_headers: bool = False) -> Any:
        if not self.base_url:
            raise AdapterError("设备配置缺少 base_url（例：http://192.168.1.1:8898）")
        url = self.base_url.rstrip("/") + path
        headers = {
            "Accept": "application/json, application/gzip, */*",
            "User-Agent": "opmanager-nas/1.2",
        }
        if auth and self.token:
            headers["X-Agent-Token"] = self.token
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        effective_timeout = float(timeout or max(8.0, self.timeout))
        try:
            with urllib.request.urlopen(req, timeout=effective_timeout) as resp:
                body = resp.read()
                resp_headers = {k: v for k, v in resp.headers.items()}
                status = int(getattr(resp, "status", 200))
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            code = ""
            msg = f"HTTP {exc.code}"
            try:
                obj = json.loads(raw.decode("utf-8", "replace"))
                if isinstance(obj, dict):
                    code = str(obj.get("code", ""))
                    msg = str(obj.get("error") or msg)
            except (json.JSONDecodeError, UnicodeDecodeError):
                text = raw.decode("utf-8", "replace").strip()
                if text:
                    msg = text[:200]
            if exc.code in (401, 403) and code not in {"write_disabled"}:
                raise AuthError(
                    f"路由器插件鉴权失败（HTTP {exc.code}，{code or 'unauthorized'}）：{msg}。"
                    f"请检查环境变量 {token_env_name(self.device_id)} 是否与路由器 "
                    "/etc/config/openwrt_manager 中的 token 一致"
                ) from exc
            raise AdapterError(f"路由器插件返回错误（HTTP {exc.code}，{code or 'error'}）：{msg}") from exc
        except urllib.error.URLError as exc:
            raise AdapterError(
                f"无法连接路由器插件 {self.base_url}：{exc.reason}。"
                "请确认路由器上 openwrt-manager-agent 已运行、防火墙放行 8898 端口，且 NAS 到路由器网络可达"
            ) from exc
        except (TimeoutError, socket.timeout, OSError) as exc:
            raise AdapterError(f"连接路由器插件 {self.base_url} 失败：{exc}") from exc

        if want_headers:
            return status, resp_headers, body
        if not body:
            return {}
        try:
            return json.loads(body.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise AdapterError("路由器插件返回的不是合法 JSON") from exc

    def _json(self, method: str, path: str, payload: dict[str, Any] | None = None,
              timeout: float | None = None, auth: bool = True) -> dict[str, Any]:
        obj = self._http(method, path, payload=payload, timeout=timeout, auth=auth)
        if not isinstance(obj, dict):
            raise AdapterError("路由器插件返回格式异常（期望 JSON 对象）")
        if obj.get("ok") is False:
            code = obj.get("code") or "error"
            raise AdapterError(f"路由器插件操作失败（{code}）：{obj.get('error') or '未知错误'}")
        return obj

    # ---------- 只读接口 ----------
    def probe(self) -> dict[str, Any]:
        obj = self._json("GET", "/api/v1/health", auth=False, timeout=max(4.0, min(self.timeout, 8.0)))
        return {
            "reachable": True,
            "simulated": False,
            "adapter": self.adapter_type,
            "base_url": self.base_url,
            "service": obj.get("service", "openwrt-manager-agent"),
            "version": obj.get("version", ""),
            "token_configured": bool(self.token),
        }

    def login(self) -> dict[str, Any]:
        obj = self._json("GET", "/api/v1/status", timeout=max(8.0, self.timeout))
        device = obj.get("device") or {}
        agent = obj.get("agent") or {}
        return {
            "logged_in": True,
            "token_ok": True,
            "agent_version": agent.get("version"),
            "allow_write": agent.get("allow_write"),
            "model": device.get("model"),
            "firmware": device.get("firmware"),
        }

    def collect(self) -> dict[str, Any]:
        obj = self._json("GET", "/api/v1/status", timeout=max(10.0, self.timeout))
        device = dict(obj.get("device") or {})
        device["id"] = self.device_id
        device.setdefault("name", self.name)
        if not device.get("vendor"):
            distro = str(device.get("distro") or "").lower()
            firmware = str(device.get("firmware") or "").lower()
            if "merlin" in distro or "merlin" in firmware or "asuswrt" in distro or "asuswrt" in firmware:
                device["vendor"] = "ASUSWRT-Merlin"
            else:
                device["vendor"] = self.vendor
        obj["device"] = device
        obj["online"] = True
        obj["simulated"] = False
        obj["source"] = "openwrt-manager-agent"
        obj["collected_at"] = obj.get("collected_at") or now_iso()
        obj.setdefault("agent", {})
        obj.setdefault("system", {})
        obj.setdefault("wan", {})
        obj.setdefault("usb_wan", {})
        obj.setdefault("features", {})
        obj.setdefault("hnat", {})
        obj.setdefault("ports", [])
        obj.setdefault("wifi", [])
        clients = obj.setdefault("clients", [])
        if isinstance(clients, list):
            for client in clients:
                if not isinstance(client, dict):
                    continue
                info = identify_client(client)
                client["vendor"] = info["vendor"]
                client["vendor_display"] = info["vendor_display"]
                client["vendor_source"] = info["vendor_source"]
                client["mac_randomized"] = info["mac_randomized"]
                client["recognized_name"] = info["recognized_name"]
                client["device_type"] = info["device_type"]
                client["identification_source"] = info["identification_source"]
        obj.setdefault("mesh", {})
        return obj

    # ---------- 写操作 ----------
    def _action(self, action: str, params: dict[str, Any] | None = None,
                dry_run: bool = False, confirm: bool = True,
                timeout: float | None = None) -> dict[str, Any]:
        payload = {
            "action": action,
            "params": params or {},
            "confirm": bool(confirm),
            "dry_run": bool(dry_run),
        }
        if action in {"wifi_reload", "set_wifi"}:
            timeout = max(timeout or 0, 36.0)
        if action in {"bind_client", "unbind_client"}:
            timeout = max(timeout or 0, 40.0)
        if action in {"set_wan", "set_lan"}:
            timeout = max(timeout or 0, 45.0)
        obj = self._json("POST", "/api/v1/action", payload=payload, timeout=timeout)
        result = obj.get("result")
        if not isinstance(result, dict):
            result = {"value": result}
        result = dict(result)
        result.setdefault("action", action)
        if obj.get("took_ms") is not None:
            result.setdefault("agent_took_ms", obj.get("took_ms"))
        return result

    def reboot(self) -> dict[str, Any]:
        return self._action("reboot", {}, confirm=True)

    def wifi_reload(self) -> dict[str, Any]:
        return self._action("wifi_reload", {}, confirm=True)

    def wol(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        mac = str((params or {}).get("mac", "")).strip()
        if not mac:
            raise AdapterError("缺少 MAC 地址")
        return self._action("wol", {"mac": mac})

    @staticmethod
    def _wifi_clean_params(params: dict[str, Any]) -> dict[str, Any]:
        clean: dict[str, Any] = {}
        for key in ("ssid", "channel", "encryption"):
            value = params.get(key)
            if value is not None and str(value).strip() != "":
                clean[key] = str(value).strip()
        key_value = params.get("key")
        if key_value is not None and str(key_value) != "":
            clean["key"] = str(key_value)
        enabled = params.get("enabled")
        if enabled not in (None, "", "unchanged"):
            if isinstance(enabled, str):
                clean["enabled"] = enabled.strip().lower() in {"1", "true", "on", "yes", "开启"}
            else:
                clean["enabled"] = bool(enabled)
        return clean

    @staticmethod
    def _is_smart_connect(params: dict[str, Any]) -> bool:
        raw = params.get("smart_connect")
        if isinstance(raw, bool):
            return raw
        if str(raw or "").strip().lower() in {"1", "true", "on", "yes", "开启"}:
            return True
        band = str(params.get("band", "")).strip().lower()
        return band in {"both", "all", "dual", "双频合一"}

    def set_wifi_unified(self, params: dict[str, Any] | None = None, between_bands=None) -> dict[str, Any]:
        """双频合一：优先询问插件一次写两个频段；旧插件不支持时回退为 2.4G/5G 分别写入。"""
        params = params or {}
        clean = self._wifi_clean_params(params)
        if not clean:
            raise AdapterError("没有需要修改的参数（SSID / 信道 / 开关 / 密码至少填写一项）")
        payload = dict(clean)
        payload["band"] = "both"
        payload["smart_connect"] = True
        try:
            result = self._action("set_wifi", payload, confirm=True)
            if isinstance(result, dict):
                result.setdefault("smart_connect", True)
                result.setdefault("mode", "dual_band_unified")
                result.setdefault("bands", ["2.4G", "5G"])
            return result
        except AdapterError as exc:
            msg = str(exc)
            lower = msg.lower()
            if not any(token in lower for token in ("invalid_band", "band ", "band=", "频段", "band 必须")):
                raise
            results: dict[str, Any] = {}
            failures: list[str] = []
            for band in ("2.4G", "5G"):
                band_payload = dict(clean)
                band_payload["band"] = band
                try:
                    results[band] = self._action("set_wifi", band_payload, confirm=True)
                except Exception as band_exc:  # noqa: BLE001
                    failures.append(f"{band}：{band_exc}")
                else:
                    if band == "2.4G" and callable(between_bands):
                        between_bands()
            if failures:
                raise AdapterError("双频合一写入失败：" + "；".join(failures)) from exc
            return {
                "accepted": True,
                "smart_connect": True,
                "mode": "dual_band_unified",
                "bands": ["2.4G", "5G"],
                "results": results,
                "fallback": "插件不支持双频写入，已改为 2.4G/5G 分频写入相同 SSID/加密/密码",
            }

    def set_wifi(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        if self._is_smart_connect(params):
            return self.set_wifi_unified(params)
        band = str(params.get("band", "")).strip()
        if not band:
            raise AdapterError("缺少频段 band（2.4G / 5G）")
        clean: dict[str, Any] = {"band": band}
        clean.update(self._wifi_clean_params(params))
        if set(clean.keys()) <= {"band"}:
            raise AdapterError("没有需要修改的参数（SSID / 信道 / 开关 / 密码至少填写一项）")
        return self._action("set_wifi", clean, confirm=True)

    def perform(self, action: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        if action == "reboot":
            return self.reboot()
        if action == "wifi_reload":
            return self.wifi_reload()
        if action == "wol":
            return self.wol(params)
        if action == "set_wifi":
            return self.set_wifi(params)
        if action == "bind_client":
            mac = str(params.get("mac") or "").strip()
            ip = str(params.get("ip") or "").strip()
            if not mac or not ip:
                raise AdapterError("绑定操作缺少 MAC 或 IP")
            clean = {"mac": mac, "ip": ip}
            if params.get("name"):
                clean["name"] = str(params["name"]).strip()
            return self._action("bind_client", clean, confirm=True)
        if action == "unbind_client":
            mac = str(params.get("mac") or "").strip()
            if not mac:
                raise AdapterError("解绑操作缺少 MAC")
            return self._action("unbind_client", {"mac": mac}, confirm=True)
        if action == "set_wan":
            return self.set_wan(params)
        if action == "set_lan":
            return self.set_lan(params)
        if action == "mesh_pair":
            raise UnsupportedAction("QWRT / OpenWRT 路由器不支持 Mesh 配对操作")
        raise UnsupportedAction(f"未知操作: {action}")

    def set_wan(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        mode = str(params.get("mode") or "").strip().lower()
        if not mode:
            raise AdapterError("缺少 WAN 模式（pppoe / dhcp / ap / static / usb_wan）")
        clean: dict[str, Any] = {"mode": mode}
        for key in ("username", "password", "ipaddr", "netmask", "gateway"):
            if key in params and params.get(key) is not None:
                clean[key] = str(params.get(key))
        if "dns_servers" in params:
            value = params.get("dns_servers")
            clean["dns_servers"] = list(value) if isinstance(value, (list, tuple)) else str(value or "")
        return self._action("set_wan", clean, confirm=True)

    def set_lan(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        clean: dict[str, Any] = {}
        for key in ("ipaddr", "netmask", "leasetime", "dhcp_start", "dhcp_end"):
            if key in params and params.get(key) is not None and str(params.get(key)).strip() != "":
                clean[key] = str(params.get(key)).strip()
        if "dhcp_enabled" in params and params.get("dhcp_enabled") is not None:
            value = params.get("dhcp_enabled")
            if isinstance(value, str):
                clean["dhcp_enabled"] = value.strip().lower() in {"1", "true", "on", "yes", "开启"}
            else:
                clean["dhcp_enabled"] = bool(value)
        if "dns_servers" in params:
            value = params.get("dns_servers")
            clean["dns_servers"] = list(value) if isinstance(value, (list, tuple)) else str(value or "")
        if not clean:
            raise AdapterError("没有需要修改的 LAN 参数")
        return self._action("set_lan", clean, confirm=True)

    # ---------- 流量 / 应用包 / 网络配置 ----------
    def get_network(self) -> dict[str, Any]:
        return self._json("GET", "/api/v1/network", timeout=max(10.0, self.timeout))

    def get_traffic(self) -> dict[str, Any]:
        return self._json("GET", "/api/v1/traffic", timeout=max(10.0, self.timeout))

    def list_packages(self) -> dict[str, Any]:
        return self._json("GET", "/api/v1/packages", timeout=max(20.0, self.timeout))

    def install_package(self, filename: str, data: bytes) -> dict[str, Any]:
        self._require_token()
        if not self.base_url:
            raise AdapterError("设备配置缺少 base_url")
        url = self.base_url.rstrip("/") + "/api/v1/packages/install"
        headers = {
            "Accept": "application/json",
            "User-Agent": "opmanager-nas/1.2",
            "X-Agent-Token": self.token,
            "X-Package-Filename": filename,
            "Content-Type": "application/octet-stream",
        }
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                body = resp.read()
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            code = ""
            msg = f"HTTP {exc.code}"
            output = ""
            try:
                obj = json.loads(raw.decode("utf-8", "replace"))
                if isinstance(obj, dict):
                    code = str(obj.get("code", ""))
                    msg = str(obj.get("error") or msg)
                    output = str(obj.get("output") or "")
            except (json.JSONDecodeError, UnicodeDecodeError):
                msg = raw.decode("utf-8", "replace").strip()[:300] or msg
            if exc.code in (401, 403):
                raise AuthError(f"路由器插件鉴权失败（HTTP {exc.code}）：{msg}") from exc
            raise AdapterError(f"安装包下发失败（HTTP {exc.code}，{code or 'error'}）：{msg}" + (f"\n{output}" if output else "")) from exc
        except urllib.error.URLError as exc:
            raise AdapterError(f"无法连接路由器插件 {self.base_url}：{exc.reason}") from exc
        except (TimeoutError, socket.timeout, OSError) as exc:
            raise AdapterError(f"安装包下发失败：{exc}") from exc
        try:
            obj = json.loads(body.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise AdapterError("路由器插件返回的不是合法 JSON") from exc
        if not isinstance(obj, dict) or obj.get("ok") is False:
            raise AdapterError(f"安装包下发失败：{(obj or {}).get('error') or obj}")
        return obj

    def remove_package(self, name: str) -> dict[str, Any]:
        self._require_token()
        return self._json(
            "POST",
            "/api/v1/packages/remove",
            payload={"name": name},
            timeout=max(120.0, self.timeout),
        )

    # ---------- 备份 ----------
    def backup_config(self) -> tuple[str, bytes, str]:
        self._require_token()
        _status, headers, body = self._http(
            "GET", "/api/v1/backup", timeout=max(20.0, self.timeout), want_headers=True
        )
        if not body:
            raise AdapterError("路由器插件返回了空备份内容")
        lower_headers = {k.lower(): v for k, v in headers.items()}
        filename = str(lower_headers.get("x-backup-filename", "")).strip()
        if not filename:
            disp = str(lower_headers.get("content-disposition", ""))
            match = re.search(r'filename="?([^";]+)"?', disp)
            if match:
                filename = match.group(1)
        if not filename:
            filename = f"opmanager-backup-{datetime.now():%Y%m%d-%H%M%S}.tar.gz"
        filename = filename.replace("\\", "/").split("/")[-1] or "backup.tar.gz"
        mime = str(lower_headers.get("content-type") or "application/gzip").split(";")[0].strip()
        return filename, body, mime or "application/gzip"