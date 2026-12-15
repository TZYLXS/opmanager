from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from ..storage import now_iso
from .base import AdapterError, AuthError, RouterAdapter, UnsupportedAction

# 已确认的 dynaform/UCI 错误码（其余负数按业务错误处理）。
CODE_OK = 0
# 明确属于“未登录/会话失效”的 HTTP 状态。
AUTH_HTTP_STATUS = {401, 403}
# 凭据或锁定类错误后，进程内冷却，避免按轮询反复提交错误密码触发更严锁定。
AUTH_FAIL_COOLDOWN_SEC = 1800

_AUTH_PSK = {0: "mixed-psk", 1: "WPA-PSK", 2: "WPA2-PSK"}
_CIPHER = {0: "auto", 1: "AES", 2: "TKIP"}
_ROUTER_MODE = {"0": "路由模式", "1": "桥接/AP 模式"}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any):  # type: ignore[override]
        return None


def _js_encode(value: Any) -> Any:
    """复刻前端 JSON.stringify 回调：仅对字符串标量做 encodeURIComponent。

    对象的 key 不编码；字母数字与常见符号编码后不变，因此普通密码不受影响，
    含特殊字符的密码也能与原厂 jQuery 请求保持一致。
    """
    if isinstance(value, str):
        return urllib.parse.quote(value, safe="!~*'()")
    if isinstance(value, dict):
        return {k: _js_encode(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_js_encode(v) for v in value]
    return value


def _parse_json(text: str) -> dict[str, Any] | None:
    text = (text or "").strip()
    if not text:
        return None
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        try:
            return json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            return None
    return None


def _norm_mac(value: Any) -> str:
    if not value:
        return ""
    return str(value).strip().replace("-", ":").upper()


def _decode_name(value: Any) -> str:
    if value is None:
        return ""
    text = str(value)
    # 主机名/SSID 在固件里以 URL 编码存储；最多解两层，兼容个别二次编码。
    for _ in range(2):
        if "%" not in text:
            break
        try:
            decoded = urllib.parse.unquote(text)
        except Exception:
            break
        if decoded == text:
            break
        text = decoded
    return text


def _first_entry(row: Any) -> dict[str, Any]:
    """online_host/connected_ext 是 [{host_info_N: {...}}]，解开包裹键。"""
    if isinstance(row, dict):
        if len(row) == 1:
            inner = next(iter(row.values()))
            return inner if isinstance(inner, dict) else {}
        return row
    return {}


class TPLinkDynaformAdapter(RouterAdapter):
    """TP-Link 运营商 dynaform/UCI 固件适配器（WTA301 实测）。

    协议要点（基于测试设备抓包整理）：
    - 登录：POST / ，JSON ``{"method":"do","login":{"username":...,"password":...}}``，
      成功响应 ``error_code=0`` 且带 URL 编码的 ``stok``；前端 decodeURIComponent 后存 sessionStorage。
    - 数据：POST ``/stok=<encodeURIComponent(stok)>/ds``，JSON 体为 UCI 风格
      ``{"<section>":{"name":[...]} 或 {"table":"..."},"method":"get"}``。
    - 终端表 ``hosts_info.online_host``；Mesh 角色 ``mapd.role_selection`` /
      ``custom_mapd.pair_cfg``；从节点 ``hyfi.connected_ext``；
      无线 ``wireless.wlan_host_2g/5g`` 与 ``custom_wireless.wifi_switch``。
    - 未登录的 /cgi-bin、/ds 会 302 到 / 或返回 401。
    """

    adapter_type = "tplink_dynaform"
    vendor = "TP-LINK CTC"

    # 进程级失败冷却（同一适配器类的所有实例共享，避免重建对象后丢失）。
    _login_blocked_until = 0.0
    _last_auth_code: Any = None

    def __init__(self, config: dict[str, Any]):
        super().__init__(config)
        # 局域网请求必须绕过本机系统代理（代理会拦截/改写路由器请求）。
        self._opener = urllib.request.build_opener(
            _NoRedirect,
            urllib.request.ProxyHandler({}),
        )
        self._stok = ""
        self._logged_in = False

    # ---------- 底层 HTTP ----------

    def _http(self, path: str, payload: dict[str, Any] | None = None,
              timeout: float | None = None) -> dict[str, Any]:
        url = path if path.startswith("http") else f"{self.base_url}{path}"
        data = None
        headers = {
            "User-Agent": "router-manager/0.2 (+local)",
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": self.base_url + "/",
        }
        if payload is not None:
            data = json.dumps(_js_encode(payload), ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=UTF-8"
        req = urllib.request.Request(
            url, data=data, headers=headers,
            method="POST" if payload is not None else "GET",
        )
        try:
            with self._opener.open(req, timeout=timeout or self.timeout) as resp:
                body = resp.read(2 * 1024 * 1024).decode("utf-8", errors="replace")
                return {"status": resp.status, "location": resp.headers.get("Location", ""),
                        "body": body}
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read(65536).decode("utf-8", errors="replace")
            except Exception:
                pass
            return {"status": exc.code,
                    "location": exc.headers.get("Location", "") if exc.headers else "",
                    "body": body}
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise AdapterError(f"无法连接路由器 {self.base_url}: {exc}") from exc

    @staticmethod
    def _is_login_required(status: int, body: str, location: str) -> bool:
        if status in AUTH_HTTP_STATUS:
            return True
        if status in (301, 302) and location:
            return True
        # stok 失效时偶尔返回登录页 HTML 而非 JSON。
        if body and "lgPwd" in body and "authUsrPwd" in body:
            return True
        return False

    # ---------- 登录 ----------

    def login(self) -> str:
        if time.time() < type(self)._login_blocked_until:
            wait_min = int((type(self)._login_blocked_until - time.time()) / 60) + 1
            raise AuthError(
                f"最近一次登录失败（code={type(self)._last_auth_code}），"
                f"为避免触发锁定，{wait_min} 分钟内不再自动重试；请确认密码后重启服务。"
            )
        if not self.password:
            env = f"RM_PASSWORD_{re.sub(r'[^A-Za-z0-9]', '_', self.device_id).upper()}"
            raise AuthError(
                f"未配置设备密码。请设置环境变量 {env}（或在设备配置中注入）后重试。"
            )

        resp = self._http("/", {
            "method": "do",
            "login": {"username": self.username or "admin", "password": self.password},
        }, timeout=max(self.timeout, 10))

        status, body = resp["status"], resp["body"]
        data = _parse_json(body)
        if data is None:
            if self._is_login_required(status, body, resp.get("location", "")):
                code = f"http_{status}"
            else:
                code = "bad_response"
            type(self)._last_auth_code = code
            type(self)._login_blocked_until = time.time() + AUTH_FAIL_COOLDOWN_SEC
            raise AuthError(f"登录响应无法解析（HTTP {status}），已进入冷却：{body[:200]}")

        code = data.get("error_code", data.get("err_code"))
        stok = data.get("stok")
        if code == CODE_OK and stok:
            self._stok = urllib.parse.unquote(str(stok))
            self._logged_in = True
            type(self)._login_blocked_until = 0.0
            type(self)._last_auth_code = None
            return self._stok

        # 明确的凭据/锁定错误：冷却，避免轮询反复提交。
        type(self)._last_auth_code = code
        type(self)._login_blocked_until = time.time() + AUTH_FAIL_COOLDOWN_SEC
        hint = "用户名或密码错误"
        if isinstance(code, int) and code in (-40407,):
            # -40407 在已登录页面的附属查询中也可能出现，这里仅在登录口返回时提示。
            hint = "认证被拒绝（可能密码错误或需要等待锁定解除）"
        raise AuthError(f"登录失败 error_code={code}：{hint}。已暂停自动重试 30 分钟。")

    def _ds(self, payload: dict[str, Any], *, _relogin: bool = True) -> dict[str, Any]:
        if not self._logged_in or not self._stok:
            self.login()
        enc_stok = urllib.parse.quote(self._stok, safe="!~*'()")
        resp = self._http(f"/stok={enc_stok}/ds", payload)
        status, body = resp["status"], resp["body"]

        if self._is_login_required(status, body, resp.get("location", "")):
            self._logged_in = False
            self._stok = ""
            if _relogin:
                self.login()
                return self._ds(payload, _relogin=False)
            raise AuthError("会话失效且重新登录后仍被拒绝。")

        data = _parse_json(body)
        if data is None:
            raise AdapterError(f"/ds 返回非 JSON（HTTP {status}）：{body[:200]}")
        return data

    # ---------- 免登录探测 ----------

    def probe(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "reachable": False,
            "base_url": self.base_url,
            "adapter": self.adapter_type,
            "login_implemented": True,
        }
        try:
            resp = self._http("/", timeout=self.timeout)
            body = resp.get("body", "")
            result["status"] = resp.get("status")
            if resp.get("status") == 200 and "WTA301" in body or "dynaform" in body:
                result["reachable"] = True
            m = re.search(r"<title>(.*?)</title>", body, re.I | re.S)
            if m:
                result["title"] = m.group(1).strip()
            pro = re.search(r'var\s+proName\s*=\s*"([^"]+)"', body)
            if pro:
                result["product_name"] = pro.group(1)
        except AdapterError as exc:
            result["error"] = str(exc)
        return result

    # ---------- 采集 ----------

    def collect(self) -> dict[str, Any]:
        errors: list[str] = []

        def safe(label: str, payload: dict[str, Any]) -> dict[str, Any]:
            try:
                return self._ds(payload)
            except (AuthError, AdapterError) as exc:
                errors.append(f"{label}: {exc}")
                return {}

        device_raw = safe("device", {
            "device_info": {"name": "info"},
            "system": {"name": ["sys", "sys_mode"]},
            "network": {"name": ["iface_mac", "lan", "wan_status"]},
            "method": "get",
        })
        hosts_raw = safe("hosts", {"hosts_info": {"table": "online_host"}, "method": "get"})
        mesh_raw = safe("mesh", {
            "mapd": {"name": ["role_selection"]},
            "custom_mapd": {"name": ["pair_cfg"]},
            "hyfi": {"table": "connected_ext"},
            "method": "get",
        })
        switch_raw = safe("wifi_switch", {
            "custom_wireless": {"name": ["wifi_switch"]}, "method": "get",
        })
        wifi_2g = safe("wifi_2g", {"wireless": {"name": "wlan_host_2g"}, "method": "get"})
        wifi_5g = safe("wifi_5g", {"wireless": {"name": "wlan_host_5g"}, "method": "get"})

        info = (device_raw.get("device_info") or {}).get("info") or {}
        net = device_raw.get("network") or {}
        system = device_raw.get("system") or {}
        lan = net.get("lan") or {}
        wan = net.get("wan_status") or {}
        iface_mac = net.get("iface_mac") or {}
        mode_raw = str((system.get("sys_mode") or {}).get("mode", ""))
        pair_cfg = (mesh_raw.get("custom_mapd") or {}).get("pair_cfg") or {}
        role_sel = (mesh_raw.get("mapd") or {}).get("role_selection") or {}

        clients = self._map_clients(hosts_raw)
        agents = self._map_agents(mesh_raw)
        wifi = self._map_wifi(switch_raw, wifi_2g, wifi_5g)

        model = info.get("device_model") or info.get("device_info") or "WTA301"
        lan_ip = lan.get("ipaddr") or self._host_from_url()
        controller = {
            "id": self.device_id,
            "name": self.name,
            "model": model,
            "ip": lan_ip,
            "mac": _norm_mac(iface_mac.get("factory") or iface_mac.get("eth0")),
            "status": "online",
            "backhaul": "本地",
            "rssi_dbm": None,
            "clients": len(clients),
            "role": pair_cfg.get("role") or ("controller" if str(role_sel.get("role")) == "1" else ""),
        }

        result = {
            "online": bool(info) and not errors,
            "simulated": False,
            "collected_at": now_iso(),
            "device": {
                "id": self.device_id,
                "name": self.name,
                "vendor": "TP-LINK / 中国电信定制",
                "model": model,
                "hardware": info.get("hw_version", ""),
                "firmware": info.get("sw_version", ""),
                "mac": _norm_mac(iface_mac.get("factory") or iface_mac.get("eth0")),
                "mode": _ROUTER_MODE.get(mode_raw, f"mode={mode_raw}" if mode_raw else ""),
                "mesh_role": pair_cfg.get("role", ""),
                "domain": info.get("domain_name", ""),
                "uptime_sec": int(wan.get("up_time") or 0) or None,
            },
            "wan": {
                "internet": str(wan.get("link_status", "")) == "1",
                "status": "connected" if str(wan.get("link_status")) == "1" else "disconnected",
                "ip": wan.get("ipaddr", ""),
                "gateway": wan.get("gateway", ""),
                "dns": [x for x in (wan.get("pri_dns"), wan.get("snd_dns")) if x],
                "proto": wan.get("proto", ""),
                "uptime_sec": int(wan.get("up_time") or 0) or None,
            },
            "lan": {
                "ip": lan_ip,
                "netmask": lan.get("netmask", ""),
                "mac": _norm_mac(lan.get("macaddr")),
            },
            "wifi": wifi,
            "clients": clients,
            "mesh": {
                "supported": bool(pair_cfg or role_sel),
                "standard": "EasyMesh / e-Link（mapd）",
                "roaming_switch": str(pair_cfg.get("roaming_switch", "")) == "1",
                "mesh_mode": pair_cfg.get("mesh_mode", ""),
                "controller": controller,
                "agents": agents,
            },
        }
        if errors:
            result["collect_errors"] = errors
            # 设备基础信息拿到时仍视为在线，错误仅影响个别模块。
            result["online"] = bool(info)
        return result

    def _host_from_url(self) -> str:
        m = re.match(r"https?://([^/:]+)", self.base_url)
        return m.group(1) if m else ""

    def _map_clients(self, hosts_raw: dict[str, Any]) -> list[dict[str, Any]]:
        table = (hosts_raw.get("hosts_info") or {}).get("online_host") or []
        clients: list[dict[str, Any]] = []
        if not isinstance(table, list):
            return clients
        for row in table:
            h = _first_entry(row)
            if not h or not h.get("mac"):
                continue
            wireless = str(h.get("wifi_mode", "")) == "1"
            name = _decode_name(h.get("hostname")) or _norm_mac(h.get("mac"))
            clients.append({
                "name": name,
                "mac": _norm_mac(h.get("mac")),
                "ip": h.get("ip", ""),
                "ipv6": h.get("ipv6", "") if h.get("ipv6") not in ("::",) else "",
                "online": True,
                "wired": not wireless,
                "connection": "Wi-Fi" if wireless else "有线",
                "rssi_dbm": None,
                "tx_rate_mbps": None,
                "rx_rate_mbps": None,
                "is_mesh": str(h.get("is_mesh", "0")) == "1",
                "is_current": str(h.get("is_cur_host", "0")) == "1",
                "blocked": str(h.get("blocked", "0")) == "1",
                "up_speed_raw": h.get("up_speed", "0"),
                "down_speed_raw": h.get("down_speed", "0"),
            })
        clients.sort(key=lambda c: (not c.get("is_current"), c.get("ip", "")))
        return clients

    def _map_agents(self, mesh_raw: dict[str, Any]) -> list[dict[str, Any]]:
        table = (mesh_raw.get("hyfi") or {}).get("connected_ext") or []
        agents: list[dict[str, Any]] = []
        if not isinstance(table, list):
            return agents
        for row in table:
            n = _first_entry(row)
            if not n or not n.get("mac"):
                continue
            try:
                rate_bps = int(n.get("rate") or 0)
            except (TypeError, ValueError):
                rate_bps = 0
            try:
                sta = int(n.get("sta_num_host") or 0) + int(n.get("sta_num_guest") or 0)
            except (TypeError, ValueError):
                sta = None
            agents.append({
                "id": _norm_mac(n.get("mac")),
                "name": _decode_name(n.get("name")) or "Mesh 节点",
                "model": n.get("hw_version", "") or "WTA301",
                "ip": n.get("ip", ""),
                "mac": _norm_mac(n.get("mac")),
                "status": "online",
                "backhaul": "已连接",
                "backhaul_type": n.get("uplink_type", ""),
                "link_rate_mbps": round(rate_bps / 1_000_000) if rate_bps else None,
                "clients": sta,
                "firmware": n.get("cur_fw_version", ""),
                "parent_mac": _norm_mac(n.get("parent_router")),
                "rssi_dbm": None,
                "uptime_sec": None,
            })
        return agents

    def _map_wifi(self, switch_raw: dict[str, Any], g2: dict[str, Any],
                  g5: dict[str, Any]) -> list[dict[str, Any]]:
        switch = (switch_raw.get("custom_wireless") or {}).get("wifi_switch") or {}
        radios = [
            ("2.4G", "wlan_host_2g", g2, switch.get("enable_2g")),
            ("5G", "wlan_host_5g", g5, switch.get("enable_5g")),
        ]
        result: list[dict[str, Any]] = []
        for band, key, raw, master in radios:
            w = (raw.get("wireless") or {}).get(key) or {}
            if not w:
                continue
            enabled = str(w.get("enable", "0")) == "1"
            # 总开关显式为 off 时以总开关为准；为 on/缺失时尊重射频 enable。
            if str(master).lower() == "off":
                enabled = False
            auth = _AUTH_PSK.get(int(w.get("auth", -1)) if str(w.get("auth", "")).isdigit() else -1,
                                "加密")
            cipher = _CIPHER.get(int(w.get("cipher", -1)) if str(w.get("cipher", "")).isdigit() else -1, "")
            channel = w.get("channel", "0")
            result.append({
                "band": band,
                "ssid": _decode_name(w.get("ssid")) or "(隐藏/未命名)",
                "enabled": enabled,
                "channel": "自动" if str(channel) == "0" else str(channel),
                "width": str(w.get("bandwidth", "")),
                "security": f"{auth}/{cipher}".strip("/"),
                "ssid_broadcast": str(w.get("ssidbrd", "1")) == "1",
                "clients": None,
                # 刻意不映射 key（无线密码），避免进入快照、事件与前端。
            })
        return result

    # ---------- 写操作：协议未逆向，明确拒绝而非伪造 ----------

    def reboot(self) -> dict[str, Any]:
        raise UnsupportedAction("WTA301 重启写接口尚未抓包确认，已拒绝执行。")

    def set_wifi(self, params: dict[str, Any]) -> dict[str, Any]:
        raise UnsupportedAction("WTA301 Wi-Fi 写接口尚未抓包确认，已拒绝执行。")

    def mesh_pair(self, params: dict[str, Any]) -> dict[str, Any]:
        raise UnsupportedAction("WTA301 Mesh 配对写接口尚未抓包确认，已拒绝执行。")

    def backup_config(self) -> tuple[str, bytes, str]:
        raise UnsupportedAction("WTA301 原厂配置导出接口尚未抓包确认。")

    def diagnostic_json(self) -> str:
        return json.dumps(self.probe(), ensure_ascii=False, indent=2)
