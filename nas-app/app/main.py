from __future__ import annotations

import base64
import binascii
import gzip
import hashlib
import inspect
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

from . import __version__
from .auth import (
    AdminAuthError,
    AuthManager,
    COOKIE_NAME as AUTH_COOKIE_NAME,
    LoginRateLimiter,
    MAX_PASSWORD_LEN,
    MIN_PASSWORD_LEN,
    SESSION_TTL_SEC,
    validate_password_policy,
)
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
    delete_device_record,
    gateway_host_from_base_url,
    installed_edition,
    load_config,
    normalize_base_url,
    password_env_name,
    public_device_config,
    remove_device_env,
    token_env_name,
    update_device_env,
    update_device_record,
    update_config_settings,
    upsert_device_records,
)
from .bridge import BridgeError, discover_bridge
from .installer import (
    InstallError,
    RepoPackageResolver,
    _package_path,
    http_register_plugin_token,
    install_router_plugin,
    parse_repo_spec,
    push_plugin_token,
    read_plugin_token,
)
from .monitor import GENERIC_DEVICE_NAME_RE, Monitor
from .reports import TrafficReportManager
from .storage import Store, now_iso, redact

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

# 标准版安装包（run-as=package）禁止以 root 身份对外提供 Web/API 服务；
# 即使生命周期脚本被绕过直接执行 python -m app.main，也在此强制拒绝。
if hasattr(os, "geteuid") and os.geteuid() == 0 and installed_edition() == "package":
    print(
        "错误：标准版 QWRT管理器 必须以专用用户 opmanager 运行，拒绝以 root 身份启动。",
        file=sys.stderr,
    )
    raise SystemExit(1)

logger = logging.getLogger("opmanager")


def friendly_bridge_name(node: dict) -> str:
    """Bridge 自动发现设备优先使用路由器型号作为名称，避免下拉菜单出现主机名/系统名。"""
    model = str(node.get("model") or "").strip()
    if model:
        return model[:64]
    return str(node.get("name") or node.get("hostname") or "").strip()[:64]


def _normalize_bridge_identity(value: object) -> str:
    return str(value or "").strip().upper().replace(":", "").replace("-", "")


def _bridge_node_identity(node: dict) -> str:
    ident = _normalize_bridge_identity(node.get("id"))
    if ident:
        return ident
    return _normalize_bridge_identity(node.get("lan_mac"))


def _device_bridge_identity(device: dict) -> str:
    ident = _normalize_bridge_identity(device.get("bridge_id"))
    if ident:
        return ident
    return _normalize_bridge_identity(device.get("lan_mac"))


def _find_existing_bridge_device(
    node: dict, devices: list[dict]
) -> tuple[dict | None, str]:
    """优先按 Bridge 稳定身份（LAN MAC）匹配已有设备，其次按 base_url 匹配。"""
    node_id = _bridge_node_identity(node)
    if node_id:
        for device in devices:
            if _device_bridge_identity(device) == node_id:
                return device, "identity"
    base_url = str(node.get("base_url") or "").strip().rstrip("/")
    if base_url:
        for device in devices:
            if str(device.get("base_url") or "").strip().rstrip("/") == base_url:
                return device, "url"
    return None, ""


def _device_display_name(device: dict | None) -> str:
    if not isinstance(device, dict):
        return ""
    return str(device.get("name") or device.get("id") or "").strip()


def _wan_is_up(wan: dict | None) -> bool:
    if not isinstance(wan, dict):
        return False
    status = str(wan.get("status") or "").strip().lower()
    return status in {"connected", "up", "online"}


def _device_identity_addrs(device_id: str, device: dict | None) -> set[str]:
    addrs: set[str] = set()
    if isinstance(device, dict):
        gw = str(device.get("gateway_ip") or "").strip()
        if gw:
            addrs.add(gw)
        try:
            host = gateway_host_from_base_url(str(device.get("base_url") or ""))
        except Exception:  # noqa: BLE001
            host = ""
        if host:
            addrs.add(host)
    snap = MONITOR.latest(device_id) or {}
    data = snap.get("data") if isinstance(snap, dict) else None
    if isinstance(data, dict):
        dev_data = data.get("device") if isinstance(data.get("device"), dict) else {}
        lan_ip = str(dev_data.get("lan_ip") or "").strip()
        if lan_ip:
            addrs.add(lan_ip)
    return addrs


def _find_upstream_device(device_id: str, gateway_ip: str, devices: list[dict]) -> dict | None:
    target = str(gateway_ip or "").strip()
    if not target:
        return None
    for device in devices:
        did = str(device.get("id") or "").strip()
        if not did or did == device_id or not device.get("enabled", True):
            continue
        if target in _device_identity_addrs(did, device):
            return device
    return None


def enrich_wan_topology(device_id: str, snap: dict | None) -> dict | None:
    """给 WAN 快照补充国王/士兵/战车拓扑角色与备注（不修改 Monitor 内存中的原快照）。"""
    if not isinstance(snap, dict):
        return snap
    data = snap.get("data")
    if not isinstance(data, dict):
        return snap
    wan = data.get("wan")
    if not isinstance(wan, dict):
        return snap

    new_snap = dict(snap)
    new_data = dict(data)
    new_wan = dict(wan)
    new_snap["data"] = new_data
    new_data["wan"] = new_wan

    if not _wan_is_up(new_wan):
        new_wan["note"] = str(new_wan.get("note") or "").strip() or "-"
        return new_snap

    devices = [d for d in CONFIG.get("devices", []) if isinstance(d, dict)]
    current = next((d for d in devices if str(d.get("id") or "") == device_id), None)
    chain: list[dict] = []
    visited = {device_id}
    cur_id = device_id
    cur_gateway = str(new_wan.get("gateway") or "").strip()
    while cur_gateway and len(chain) < 16:
        parent = _find_upstream_device(cur_id, cur_gateway, devices)
        if parent is None:
            break
        pid = str(parent.get("id") or "").strip()
        if not pid or pid in visited:
            break
        visited.add(pid)
        chain.append(parent)
        cur_id = pid
        parent_snap = MONITOR.latest(pid) or {}
        parent_data = parent_snap.get("data") if isinstance(parent_snap, dict) else None
        parent_wan = parent_data.get("wan") if isinstance(parent_data, dict) else None
        cur_gateway = str((parent_wan or {}).get("gateway") or "").strip()

    if not chain:
        role, label, note = "king", "国王", "国王"
        king = current
        king_ip = str(new_wan.get("gateway") or "").strip() or (
            next(iter(sorted(_device_identity_addrs(device_id, current))), "") if current else ""
        )
    elif len(chain) == 1:
        role, label = "soldier", "士兵"
        king = chain[0]
        king_ip = str(new_wan.get("gateway") or "").strip() or next(iter(sorted(_device_identity_addrs(str(king.get("id") or ""), king))), "")
        note = f"士兵 · 国王：{_device_display_name(king)} {king_ip}".strip()
    else:
        role, label = "chariot", "战车"
        king = chain[-1]
        king_ip = next(iter(sorted(_device_identity_addrs(str(king.get("id") or ""), king))), "")
        note = f"战车 · 国王：{_device_display_name(king)} {king_ip}".strip()

    parent = chain[0] if chain else None
    new_wan["role"] = role
    new_wan["role_label"] = label
    new_wan["role_note"] = note
    new_wan["note"] = note
    new_wan["upstream_name"] = _device_display_name(parent)
    new_wan["king_name"] = _device_display_name(king)
    new_wan["king_ip"] = king_ip
    return new_snap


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
AUTH = AuthManager()
LOGIN_LIMITER = LoginRateLimiter()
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
    "/store.css": ("store.css", "text/css; charset=utf-8"),
    "/store.js": ("store.js", "application/javascript; charset=utf-8"),
    "/store-packages.js": ("store-packages.js", "application/javascript; charset=utf-8"),
    "/icon.png": ("icon.png", "image/png"),
    "/qrcode.js": ("qrcode.js", "application/javascript; charset=utf-8"),
}

# ---------- 应用商店自动安装：按设备固件版本/架构解析并下载 OpenWRT 软件源包 ----------
STORE_INDEX_CACHE: dict[tuple[str, str, str, str], tuple[float, dict | None]] = {}
STORE_INDEX_LOCK = threading.Lock()
STORE_INDEX_TTL_SEC = 600
STORE_INDEX_MISS_TTL_SEC = 60
STORE_HTTP_TIMEOUT = 12.0
STORE_PACKAGE_MAX_BYTES = 32 * 1024 * 1024
STORE_MIRROR_TEMPLATES = (
    "https://mirrors.tuna.tsinghua.edu.cn/openwrt/releases/{release}",
    "https://mirrors.pku.edu.cn/openwrt/releases/{release}",
    "https://downloads.openwrt.org/releases/{release}",
)
STORE_DEFAULT_FEEDS = ("packages", "luci", "base", "routing", "telephony", "video", "freifunk")
STORE_PACKAGE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+._-]{0,127}$")


def _store_http_get(url: str, timeout: float = STORE_HTTP_TIMEOUT, max_bytes: int | None = None) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "opmanager-nas/2.0 (store-install)",
            "Accept": "*/*",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read((max_bytes + 1) if max_bytes else -1)
    if max_bytes and len(data) > max_bytes:
        raise ValueError(f"下载内容超过大小限制（{max_bytes} 字节）")
    return data


def _parse_opkg_index(raw: bytes) -> dict[str, dict[str, str]]:
    text = gzip.decompress(raw).decode("utf-8", "replace")
    out: dict[str, dict[str, str]] = {}
    cur: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            name = (cur.get("Package") or "").strip()
            if name:
                out[name] = cur
            cur = {}
            continue
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        cur[key.strip()] = value.strip()
    name = (cur.get("Package") or "").strip()
    if name:
        out[name] = cur
    return out


def _parse_apk_index(raw: bytes) -> dict[str, dict[str, str]]:
    obj = json.loads(raw.decode("utf-8", "replace"))
    pkgs = (obj or {}).get("packages") if isinstance(obj, dict) else {}
    out: dict[str, dict[str, str]] = {}
    if isinstance(pkgs, dict):
        for name, value in pkgs.items():
            if not isinstance(name, str):
                continue
            version = value if isinstance(value, str) else str((value or {}).get("version") or "") if isinstance(value, dict) else ""
            if not version:
                continue
            out[name] = {
                "Package": name,
                "Version": version,
                "Filename": f"{name}-{version}.apk",
                "SHA256sum": "",
                "Size": "0",
            }
    return out


def _store_load_index(release: str, arch: str, feed: str, manager: str) -> dict | None:
    key = (release, arch, feed, manager)
    now = time.time()
    with STORE_INDEX_LOCK:
        cached = STORE_INDEX_CACHE.get(key)
        if cached and cached[0] > now:
            return cached[1]
    if manager == "apk":
        rel_path = f"packages/{arch}/{feed}/index.json"
    else:
        rel_path = f"packages/{arch}/{feed}/Packages.gz"
    result: dict | None = None
    last_error = ""
    for template in STORE_MIRROR_TEMPLATES:
        base = template.format(release=release)
        url = f"{base}/{rel_path}"
        try:
            raw = _store_http_get(url, timeout=STORE_HTTP_TIMEOUT, max_bytes=24 * 1024 * 1024)
            packages = _parse_apk_index(raw) if manager == "apk" else _parse_opkg_index(raw)
            result = {
                "release": release,
                "arch": arch,
                "feed": feed,
                "manager": manager,
                "base": base,
                "packages": packages,
            }
            break
        except Exception as exc:  # noqa: BLE001
            last_error = f"{url}: {exc}"
    ttl = STORE_INDEX_TTL_SEC if result else STORE_INDEX_MISS_TTL_SEC
    with STORE_INDEX_LOCK:
        STORE_INDEX_CACHE[key] = (now + ttl, result)
    if result is None and last_error:
        logging.getLogger("opmanager").debug("store index fallback failed key=%s: %s", key, last_error)
    return result


def _store_resolve_package(
    names: list[str],
    feeds: list[str],
    release: str,
    arch: str,
    manager: str,
) -> dict:
    errors: list[str] = []
    for feed in feeds:
        idx = _store_load_index(release, arch, feed, manager)
        if not idx:
            errors.append(f"{feed}: 无法读取软件源索引")
            continue
        packages = idx.get("packages") or {}
        for wanted in names:
            entry = packages.get(wanted)
            if not entry:
                continue
            filename = os.path.basename(str(entry.get("Filename") or "").strip())
            ext = os.path.splitext(filename)[1].lower()
            if ext not in {".ipk", ".apk"} or not filename:
                continue
            safe_arch = quote(arch, safe="")
            safe_feed = quote(feed, safe="")
            safe_file = quote(filename, safe="")
            url = f"{idx['base']}/packages/{safe_arch}/{safe_feed}/{safe_file}"
            try:
                size = int(str(entry.get("Size") or "0").strip() or "0")
            except ValueError:
                size = 0
            return {
                "name": wanted,
                "version": str(entry.get("Version") or "").strip(),
                "filename": filename,
                "sha256": str(entry.get("SHA256sum") or entry.get("sha256sum") or "").strip().lower(),
                "size": size,
                "feed": feed,
                "arch": arch,
                "release": release,
                "manager": manager,
                "url": url,
                "base": idx["base"],
            }
    detail = "；".join(errors[:2]) if errors else "软件源索引中不存在该包"
    raise ValueError(
        f"未在 OpenWrt {release} / {arch} 的软件源中找到 {names[0]}（已尝试 Feed：{', '.join(feeds[:6])}；{detail}）"
    )


def _store_download_package(pkg: dict) -> bytes:
    data = _store_http_get(str(pkg["url"]), timeout=30.0, max_bytes=STORE_PACKAGE_MAX_BYTES)
    if not data:
        raise ValueError("下载到的安装包为空")
    expected = str(pkg.get("sha256") or "").strip().lower()
    if expected:
        actual = hashlib.sha256(data).hexdigest().lower()
        if actual != expected:
            raise ValueError(f"安装包 SHA256 校验失败（期望 {expected[:12]}…，实际 {actual[:12]}…）")
    return data


def _store_device_release_arch(snap_data: dict) -> tuple[str, str]:
    dev = (snap_data or {}).get("device") or {}
    release = ""
    for key in ("distro", "firmware", "revision", "os"):
        text = str(dev.get(key) or "")
        match = re.search(r"OpenWrt\D{0,8}(\d+\.\d+(?:\.\d+)?)", text, re.I)
        if match:
            release = match.group(1)
            break
    if not release:
        for key in ("firmware", "distro", "revision"):
            text = str(dev.get(key) or "")
            match = re.search(r"(\d+\.\d+\.\d+)", text)
            if match:
                release = match.group(1)
                break
    arch = str(dev.get("arch") or "").strip()
    return release, arch


def default_device_id() -> str | None:
    if ADAPTERS:
        return next(iter(ADAPTERS))
    return None


def _run_local_cmd(args: list[str], timeout: float = 15.0) -> tuple[int, str, str]:
    try:
        cp = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return cp.returncode, (cp.stdout or "").strip(), (cp.stderr or "").strip()
    except FileNotFoundError:
        return 127, "", f"未找到命令: {args[0]}"
    except Exception as exc:  # noqa: BLE001
        return 1, "", str(exc)


def _device_host(device: dict) -> str:
    for key in ("base_url", "gateway_ip"):
        raw = str(device.get(key) or "").strip()
        if not raw:
            continue
        parsed = urlparse(raw if "://" in raw else "http://" + raw)
        if parsed.hostname:
            return parsed.hostname
    return ""


def _device_port(device: dict) -> int:
    raw = str(device.get("base_url") or "").strip()
    if raw:
        parsed = urlparse(raw if "://" in raw else "http://" + raw)
        if parsed.port:
            return int(parsed.port)
    return 8898


def _active_wifi_links() -> list[dict]:
    rc, out, _err = _run_local_cmd(["nmcli", "-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device"])
    if rc != 0:
        return []
    links: list[dict] = []
    for line in out.splitlines():
        parts: list[str] = []
        cur: list[str] = []
        escaped = False
        for ch in line:
            if escaped:
                cur.append(ch)
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == ":" and len(parts) < 3:
                parts.append("".join(cur))
                cur = []
            else:
                cur.append(ch)
        parts.append("".join(cur))
        if len(parts) < 4:
            continue
        dev, typ, state, conn = parts[0], parts[1], parts[2], parts[3]
        if typ != "wifi" or not state.startswith("connected") or not conn:
            continue
        _rc, ipout, _ = _run_local_cmd(["ip", "-o", "-4", "addr", "show", "dev", dev])
        networks: list[ipaddress.IPv4Network] = []
        for l in ipout.splitlines():
            m = re.search(r"\binet\s+([0-9.]+)/([0-9]+)", l)
            if not m:
                continue
            try:
                iface = ipaddress.ip_interface(f"{m.group(1)}/{m.group(2)}")
                if isinstance(iface.network, ipaddress.IPv4Network):
                    networks.append(iface.network)
            except ValueError:
                pass
        gateway = ""
        _rc, gwo, _ = _run_local_cmd(["nmcli", "-g", "IP4.GATEWAY", "device", "show", dev])
        for token in gwo.replace(" ", "\n").splitlines():
            if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", token.strip()):
                gateway = token.strip()
                break
        links.append({"device": dev, "connection": conn, "networks": networks, "gateway": gateway})
    return links


def _active_wifi_ssid(dev: str) -> str:
    rc, out, _err = _run_local_cmd(["nmcli", "-t", "-f", "DEVICE,ACTIVE,SSID", "device", "wifi"])
    if rc != 0:
        return ""
    for line in out.splitlines():
        parts = line.split(":", 2)
        if len(parts) == 3 and parts[0] == dev and parts[1] == "yes":
            return parts[2]
    return ""


def _apply_nas_wifi_profile(plan: dict) -> dict:
    """把新的 SSID/加密/密码写入 NAS 当前使用的 NetworkManager 无线配置。"""
    result: dict = {
        "updated": False,
        "device": plan.get("device"),
        "connection": plan.get("connection"),
        "ssid": plan.get("ssid"),
        "warnings": [],
    }
    conn = str(plan.get("connection") or "")
    ssid = str(plan.get("ssid") or "")
    enc = str(plan.get("encryption") or "").strip().lower()
    key = str(plan.get("key") or "")
    if not conn or (not ssid and not enc and not key):
        return result
    args = ["nmcli", "connection", "modify", conn, "connection.autoconnect", "yes"]
    if ssid:
        args += ["802-11-wireless.ssid", ssid]
    if enc and enc != "none":
        if len(key) < 8:
            result["warnings"].append("新密码长度不足，未更新 NAS 无线配置")
            return result
        key_mgmt = "sae" if "sae" in enc else "wpa-psk"
        args += ["802-11-wireless-security.key-mgmt", key_mgmt,
                 "802-11-wireless-security.psk", key]
    if len(args) > 5:
        rc, out, err = _run_local_cmd(args)
        if rc != 0:
            msg = (err or out or "nmcli modify 失败").replace(key, "***") if key else (err or out or "nmcli modify 失败")
            result["warnings"].append(f"更新 NAS 无线配置失败：{msg[:240]}")
            return result
        result["updated"] = True
    if enc == "none":
        _rc, sec_out, _ = _run_local_cmd(
            ["nmcli", "-g", "802-11-wireless-security.key-mgmt", "connection", "show", conn]
        )
        sec = sec_out.strip()
        if sec and sec not in {"--"}:
            rc, out, err = _run_local_cmd(
                ["nmcli", "connection", "modify", conn, "remove", "802-11-wireless-security"]
            )
            if rc != 0:
                result["warnings"].append(f"清除 NAS 无线加密配置失败：{(err or out)[:240]}")
            else:
                result["updated"] = True
    _rc, ssid_out, _ = _run_local_cmd(["nmcli", "-g", "802-11-wireless.ssid", "connection", "show", conn])
    verified = ssid_out.strip()
    if verified:
        result["verified_ssid"] = verified
    if ssid and verified and verified != ssid:
        result["warnings"].append(f"NAS 无线配置 SSID 校验不一致：当前为 {verified}")
    return result


def _prepare_nas_wifi_profile(targets: list[dict], profile: dict) -> dict | None:
    links = _active_wifi_links()
    if not links:
        return None
    ssid = str(profile.get("ssid") or "").strip()
    enc = str(profile.get("encryption") or "").strip().lower()
    key = str(profile.get("key") or "")
    if not ssid and not enc and not key:
        return None
    target_ips: list[tuple[dict, ipaddress.IPv4Address]] = []
    for device in targets:
        host = _device_host(device)
        if not host:
            continue
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            continue
        if isinstance(ip, ipaddress.IPv4Address):
            target_ips.append((device, ip))
    matched_link = None
    matched_targets: list[dict] = []
    for link in links:
        hits = [d for d, ip in target_ips if any(ip in net for net in link["networks"])]
        if hits:
            matched_link = link
            matched_targets = hits
            break
    if not matched_link:
        return None
    gateway_ip = str(matched_link.get("gateway") or "")
    if not gateway_ip:
        for net in matched_link["networks"]:
            if isinstance(net, ipaddress.IPv4Network) and net.num_addresses > 2:
                gateway_ip = str(net.network_address + 1)
                break
    gateway_ids = [str(d.get("id") or "") for d in matched_targets if _device_host(d) == gateway_ip]
    if not gateway_ids:
        # 本次目标设备不是 NAS 当前无线所连的网关（例如只修改下游路由器的 Wi-Fi），无需改 NAS 配置。
        return None
    plan = {
        "device": matched_link["device"],
        "connection": matched_link["connection"],
        "old_ssid": _active_wifi_ssid(matched_link["device"]),
        "ssid": ssid,
        "encryption": enc,
        "key": key,
        "gateway_ip": gateway_ip,
        "gateway_ids": gateway_ids,
        "target_ids": [str(d.get("id") or "") for d in matched_targets],
    }
    applied = _apply_nas_wifi_profile(plan)
    plan.update(applied)
    return plan


def _wait_for_nas_wifi_reconnect(plan: dict | None, device: dict, timeout: float = 45.0) -> dict | None:
    if not plan or not plan.get("updated"):
        return None
    device_id = str(device.get("id") or "")
    if device_id not in plan.get("gateway_ids", []):
        return None
    host = _device_host(device)
    port = _device_port(device)
    ssid = str(plan.get("ssid") or "")
    old_ssid = str(plan.get("old_ssid") or "")
    dev = str(plan.get("device") or "")
    conn = str(plan.get("connection") or "")
    started = time.time()
    deadline = started + timeout
    time.sleep(2.5)
    force_tries = 0
    last_ssid = ""
    while time.time() < deadline:
        active = _active_wifi_ssid(dev) if dev else ""
        last_ssid = active
        if ssid and active and active != ssid:
            # AP 尚未切换完成，继续等待；避免在旧连接仍可用时误判已恢复。
            time.sleep(1.0)
            continue
        if not active and dev and conn and force_tries < 4:
            _run_local_cmd(["nmcli", "connection", "up", conn, "ifname", dev], timeout=15.0)
            force_tries += 1
        elif ssid and active == old_ssid and old_ssid and ssid != old_ssid and force_tries == 0:
            # 若路由器早已切换但 NM 仍显示旧 SSID，尝试触发一次重连。
            if time.time() - started > 6.0:
                _run_local_cmd(["nmcli", "connection", "up", conn, "ifname", dev], timeout=15.0)
                force_tries += 1
        if host:
            try:
                with socket.create_connection((host, port), timeout=1.5):
                    return {
                        "connected": True,
                        "waited_ms": int((time.time() - started) * 1000),
                        "active_ssid": active,
                    }
            except OSError:
                pass
        time.sleep(1.0)
    return {
        "connected": False,
        "waited_ms": int((time.time() - started) * 1000),
        "active_ssid": last_ssid,
        "warning": f"等待 NAS 无线重连超时（目标 SSID: {ssid or '-'}）",
    }


def _call_set_wifi_unified(adapter, params: dict, between_bands=None):
    method = getattr(adapter, "set_wifi_unified", None)
    if method is None:
        if hasattr(adapter, "set_wifi"):
            return adapter.set_wifi(params)
        return adapter.perform("set_wifi", params)
    if between_bands is not None:
        try:
            if "between_bands" in inspect.signature(method).parameters:
                return method(params, between_bands=between_bands)
        except (TypeError, ValueError):
            pass
    return method(params)


class Handler(BaseHTTPRequestHandler):
    server_version = f"OpenWrtManager/{__version__}"

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        logger.info("%s - %s", self.address_string(), fmt % args)

    def _json(self, status: int, payload: dict | list,
              cookies: list[str] | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for cookie in cookies or []:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def _client_ip(self) -> str:
        try:
            return str(self.client_address[0])
        except (IndexError, TypeError):
            return "unknown"

    def _cookie_token(self) -> str:
        raw = str(self.headers.get("Cookie") or "")
        if not raw:
            return ""
        cookie = SimpleCookie()
        try:
            cookie.load(raw)
        except Exception:  # noqa: BLE001
            return ""
        morsel = cookie.get(AUTH_COOKIE_NAME)
        return str(morsel.value) if morsel is not None else ""

    def _cookie_secure(self) -> bool:
        proto = str(self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        ssl_flag = str(self.headers.get("X-Forwarded-Ssl") or "").strip().lower()
        return proto == "https" or ssl_flag == "on"

    def _session_cookie(self, token: str, max_age: int = SESSION_TTL_SEC) -> str:
        parts = [
            f"{AUTH_COOKIE_NAME}={token}",
            "Path=/",
            "HttpOnly",
            "SameSite=Strict",
            f"Max-Age={int(max_age)}",
        ]
        if self._cookie_secure():
            parts.append("Secure")
        return "; ".join(parts)

    def _clear_session_cookie(self) -> str:
        return self._session_cookie("", max_age=0)

    def _is_authenticated(self) -> bool:
        return AUTH.validate_session(self._cookie_token())

    def _guard_request(self, method: str, path: str) -> bool:
        """统一访问门禁：除登录/健康检查/插件令牌回写外，全部接口与报告需已登录会话。"""
        is_api = path.startswith("/api/")
        is_report = path.startswith("/reports/")
        if not is_api and not is_report:
            return True

        if method == "GET" and path == "/api/health":
            return True
        if method == "GET" and path == "/api/auth/status":
            return True
        if method == "POST" and path in {"/api/auth/setup", "/api/auth/login", "/api/auth/logout"}:
            return True
        if method in {"GET", "POST"} and path == "/api/plugin/traffic-backup":
            # 路由器 Lite/Go 插件流量回写：由设备专属 Token 在处理器内鉴权。
            return True

        if not self._is_authenticated():
            cookies = [self._clear_session_cookie()] if self._cookie_token() else None
            self._json(
                401,
                {"ok": False, "code": "unauthorized", "error": "未登录或登录会话已过期"},
                cookies=cookies,
            )
            return False

        if method in {"POST", "DELETE", "PUT", "PATCH"}:
            if str(self.headers.get("X-Requested-With") or "") != "QWRTManager":
                self._json(403, {
                    "ok": False,
                    "code": "csrf_failed",
                    "error": "缺少请求来源校验头",
                })
                return False
            origin = str(self.headers.get("Origin") or "").strip()
            if origin:
                host = str(self.headers.get("Host") or "").strip().lower()
                origin_host = urlparse(origin).netloc.strip().lower()
                if host and origin_host and origin_host != host:
                    self._json(403, {
                        "ok": False,
                        "code": "csrf_failed",
                        "error": "跨站请求已拒绝",
                    })
                    return False
        return True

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

        if not self._guard_request("GET", path):
            return

        if path in STATIC_FILES:
            filename, mime = STATIC_FILES[path]
            self._serve_static(filename, mime)
            return

        if re.fullmatch(r"/store-assets/[A-Za-z0-9_.-]+\.png", path):
            self._serve_static(path.lstrip("/"), "image/png")
            return

        if path.startswith("/reports/"):
            self._serve_report(path[len("/reports/"):])
            return

        if path == "/api/health":
            self._json(200, {
                "ok": True,
                "version": __version__,
                "ts": now_iso(),
            })
            return

        if path == "/api/auth/status":
            corrupt = AUTH.corrupt()
            authenticated = False if corrupt else self._is_authenticated()
            self._json(200, {
                "ok": True,
                "configured": AUTH.configured(),
                "authenticated": authenticated,
                "corrupt": corrupt,
                "password_min_length": MIN_PASSWORD_LEN,
                "password_max_length": MAX_PASSWORD_LEN,
            })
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
            self._json(200, enrich_wan_topology(device_id, snap))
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

        if path == "/api/plugin/traffic-backup":
            self._handle_traffic_backup_get(query)
            return

        if path == "/api/packages":
            if query.get("scope") == "all" or query.get("device_id") == "__all__":
                self._handle_packages_all()
                return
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
                snap = MONITOR.latest(device_id) or {}
                device_arch = str(
                    ((snap.get("data") or {}).get("device") or {}).get("arch") or ""
                ).strip()
                if isinstance(result, dict) and isinstance(result.get("packages"), list):
                    patched = []
                    for pkg in result["packages"]:
                        if isinstance(pkg, dict):
                            pkg = dict(pkg)
                            if not pkg.get("arch") and device_arch:
                                pkg["arch"] = device_arch
                                pkg["arch_inferred"] = True
                        patched.append(pkg)
                    result = {**result, "packages": patched}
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
                                 "usb_wan": result.get("usb_wan") or {},
                                 "features": result.get("features") or {},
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

        if not self._guard_request("POST", path):
            return

        try:
            max_body = 45 * 1024 * 1024 if path == "/api/packages/install-batch" else 1_048_576
            body = self._read_json(max_body)
        except (json.JSONDecodeError, ValueError) as exc:
            self._json(400, {"ok": False, "error": f"无效 JSON: {exc}"})
            return

        if path == "/api/auth/setup":
            self._handle_auth_setup(body)
            return
        if path == "/api/auth/login":
            self._handle_auth_login(body)
            return
        if path == "/api/auth/logout":
            self._handle_auth_logout()
            return
        if path == "/api/auth/password":
            self._handle_auth_password(body)
            return

        parts = [p for p in path.split("/") if p]
        if path == "/api/devices/batch":
            self._handle_batch_add(body)
            return
        if path == "/api/devices/batch-test":
            self._handle_batch_test(body)
            return
        if path == "/api/devices/bridge-discover":
            self._handle_bridge_discover(body)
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
        if path == "/api/devices/issue-token":
            self._handle_issue_token(body)
            return
        if path == "/api/devices/wifi-batch":
            self._handle_wifi_batch(body)
            return
        if path == "/api/plugin/traffic-backup":
            self._handle_traffic_backup_post(body)
            return
        if path == "/api/packages/install-batch":
            self._handle_package_install_batch(body)
            return
        if path == "/api/packages/store-install":
            self._handle_package_store_install(body)
            return
        if path == "/api/packages/uninstall":
            self._handle_package_uninstall(body)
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

    def do_DELETE(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        if not self._guard_request("DELETE", path):
            return
        parts = [p for p in path.split("/") if p]
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "devices":
            device_id = parts[2]
            device = next(
                (d for d in CONFIG.get("devices", []) if str(d.get("id", "")) == device_id),
                None,
            )
            if device is None:
                self._json(404, {"ok": False, "error": "设备不存在"})
                return
            name = str(device.get("name") or device_id)
            try:
                delete_device_record(device_id)
                remove_device_env([password_env_name(device_id), token_env_name(device_id)])
            except Exception as exc:  # noqa: BLE001
                self._json(500, {"ok": False, "error": f"删除设备失败：{exc}"})
                return
            CONFIG["devices"] = [d for d in CONFIG.get("devices", []) if str(d.get("id", "")) != device_id]
            ADAPTERS.pop(device_id, None)
            os.environ.pop(password_env_name(device_id), None)
            os.environ.pop(token_env_name(device_id), None)
            try:
                MONITOR.resume(device_id)
            except Exception:  # noqa: BLE001
                pass
            STORE.append("audit", {
                "device_id": device_id,
                "action": "delete_device",
                "params": {"device_id": device_id, "name": name},
                "source": "web",
                "status": "success",
            })
            logger.info("已删除设备 %s (%s)", device_id, name)
            self._json(200, {"ok": True, "deleted": device_id, "name": name})
            return
        self._json(404, {"ok": False, "error": f"未知路径: {path}"})

    def _handle_auth_setup(self, body: dict) -> None:
        password = str(body.get("password") or "")
        confirm = body.get("password_confirm")
        if isinstance(confirm, str) and confirm != password:
            self._json(400, {"ok": False, "code": "password_mismatch", "error": "两次输入的密码不一致"})
            return
        try:
            validate_password_policy(password)
            AUTH.setup(password)
        except AdminAuthError as exc:
            self._json(exc.status, {"ok": False, "code": exc.code, "error": str(exc)})
            return
        except Exception as exc:  # noqa: BLE001
            logger.exception("初始化管理员密码失败")
            self._json(500, {"ok": False, "code": "error", "error": f"设置管理员密码失败：{exc}"})
            return
        token = AUTH.create_session()
        STORE.append("audit", {
            "device_id": "*",
            "action": "auth_setup",
            "params": {},
            "source": "web",
            "status": "success",
        })
        logger.info("已初始化管理端管理员密码（来源 IP %s）", self._client_ip())
        self._json(
            200,
            {"ok": True, "configured": True, "authenticated": True},
            cookies=[self._session_cookie(token)],
        )

    def _handle_auth_login(self, body: dict) -> None:
        client_ip = self._client_ip()
        retry = LOGIN_LIMITER.retry_after(client_ip)
        if retry > 0:
            self._json(429, {
                "ok": False,
                "code": "rate_limited",
                "error": f"尝试次数过多，请 {retry} 秒后重试",
                "retry_after": retry,
            })
            return
        password = str(body.get("password") or "")
        try:
            if not AUTH.configured():
                raise AdminAuthError("尚未设置管理员密码", "not_configured", 409)
            ok = AUTH.verify_password(password)
        except AdminAuthError as exc:
            self._json(exc.status, {"ok": False, "code": exc.code, "error": str(exc)})
            return
        except Exception as exc:  # noqa: BLE001
            logger.exception("管理员登录失败")
            self._json(500, {"ok": False, "code": "error", "error": f"登录失败：{exc}"})
            return
        if not ok:
            LOGIN_LIMITER.record_failure(client_ip)
            logger.warning("管理端登录密码错误（来源 IP %s）", client_ip)
            self._json(401, {"ok": False, "code": "invalid_credentials", "error": "管理员密码错误"})
            return
        LOGIN_LIMITER.record_success(client_ip)
        token = AUTH.create_session()
        STORE.append("audit", {
            "device_id": "*",
            "action": "login",
            "params": {"ip": client_ip},
            "source": "web",
            "status": "success",
        })
        logger.info("管理端登录成功（来源 IP %s）", client_ip)
        self._json(
            200,
            {"ok": True, "configured": True, "authenticated": True},
            cookies=[self._session_cookie(token)],
        )

    def _handle_auth_logout(self) -> None:
        token = self._cookie_token()
        if token:
            AUTH.revoke_session(token)
        self._json(200, {"ok": True, "authenticated": False}, cookies=[self._clear_session_cookie()])

    def _handle_auth_password(self, body: dict) -> None:
        current = str(body.get("current_password") or "")
        new_password = str(body.get("new_password") or "")
        confirm = body.get("new_password_confirm")
        if isinstance(confirm, str) and confirm != new_password:
            self._json(400, {"ok": False, "code": "password_mismatch", "error": "两次输入的新密码不一致"})
            return
        try:
            AUTH.change_password(current, new_password)
        except AdminAuthError as exc:
            self._json(exc.status, {"ok": False, "code": exc.code, "error": str(exc)})
            return
        except Exception as exc:  # noqa: BLE001
            logger.exception("修改管理员密码失败")
            self._json(500, {"ok": False, "code": "error", "error": f"修改管理员密码失败：{exc}"})
            return
        token = AUTH.create_session()
        STORE.append("audit", {
            "device_id": "*",
            "action": "auth_password_change",
            "params": {},
            "source": "web",
            "status": "success",
        })
        logger.info("管理端管理员密码已修改（来源 IP %s）", self._client_ip())
        self._json(
            200,
            {"ok": True, "authenticated": True},
            cookies=[self._session_cookie(token)],
        )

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
        audit_record = {
            "device_id": device_id,
            "action": audit_action,
            "params": {
                "username": username,
                "host": host,
                "token_configured": bool(token),
                "token_issued": False,
            },
            "source": "web",
            "status": "started",
        }
        MONITOR.pause(device_id)
        try:
            try:
                result = install_router_plugin(host, username, password, "", package_selector=package_selector)
                audit_record["params"].update({
                    "arch": result.get("arch"),
                    "package_manager": result.get("package_manager"),
                    "package": result.get("package"),
                    "package_version": result.get("package_version"),
                })

                verify_error: Exception | None = None
                verified = False
                for _attempt in range(3):
                    try:
                        adapter = create_adapter(device)
                        ADAPTERS[device_id] = adapter
                        if token:
                            snap = MONITOR.poll_now(device_id)
                            data = snap.get("data") or {}
                            result["agent_version"] = (data.get("agent") or {}).get("version")
                            result["model"] = (data.get("device") or {}).get("model")
                            result["verified_mode"] = "token_poll"
                        else:
                            probe = adapter.probe()
                            result["agent_version"] = probe.get("version")
                            result["model"] = ""
                            result["verified_mode"] = "health"
                        result["verified"] = True
                        result["token_configured"] = bool(token)
                        result["token_issued"] = False
                        if not token:
                            result["token_note"] = "插件默认无 Token，已安装并等待注册后由管理端一键下发 API Token"
                        verified = True
                        verify_error = None
                        break
                    except Exception as exc:  # noqa: BLE001
                        verify_error = exc
                        time.sleep(0.7)
                if verify_error is not None:
                    raise InstallError(
                        f"路由器插件已安装，但 NAS 验证失败：{verify_error}",
                        code="verify_failed",
                        output=str(result.get("log") or ""),
                    )
                if not verified:
                    raise InstallError("路由器插件已安装，但 NAS 验证失败", code="verify_failed")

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
                              "verified", "verified_mode", "agent_version", "model",
                              "token_configured", "token_issued", "token_note")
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

    def _handle_issue_token(self, body: dict) -> None:
        body = body or {}
        wanted = body.get("device_ids")
        ids = [str(i) for i in wanted if str(i)] if isinstance(wanted, list) else []
        all_devices = list(CONFIG.get("devices", []))
        if ids:
            wanted_set = set(ids)
            targets = [d for d in all_devices if str(d.get("id", "")) in wanted_set]
        else:
            targets = [d for d in all_devices if d.get("enabled", True)]
        if not targets:
            self._json(400, {"ok": False, "error": "没有可下发 Token 的已注册设备，请先添加设备"})
            return

        rotate_raw = body.get("rotate")
        rotate = rotate_raw if isinstance(rotate_raw, bool) else str(rotate_raw or "").strip().lower() in {"1", "true", "yes", "on"}
        existing_tokens = [str(d.get("token") or "").strip() for d in targets if str(d.get("token") or "").strip()]
        # 未轮换时优先复用已有共享 Token；全新注册的一批设备共享同一个新 Token，兼容 Bridge 菊花链。
        fallback_token = "" if rotate else (existing_tokens[0] if existing_tokens else "")
        if rotate or not fallback_token:
            fallback_token = secrets.token_urlsafe(24)

        results: list[dict] = []
        success = 0
        failed = 0
        for device in targets:
            device_id = str(device.get("id", ""))
            name = str(device.get("name") or device_id)
            entry: dict[str, object] = {"device_id": device_id, "name": name}
            try:
                base_url = str(device.get("base_url") or "").strip()
                host = gateway_host_from_base_url(base_url)
                username = str(device.get("username") or "root").strip() or "root"
                password = str(device.get("password") or "")
                current = str(device.get("token") or "").strip()
                token = fallback_token if (rotate or not current) else current
                masked = token[:4] + "…" + token[-4:] if len(token) > 10 else "******"

                # 情况 1：已有 Token 且不轮换，先验证是否仍可访问；可访问则无需重复下发/重启。
                if current and not rotate:
                    reuse_ok = False
                    reuse_err = ""
                    if device.get("enabled", True):
                        try:
                            adapter = create_adapter(device)
                            if hasattr(adapter, "login"):
                                adapter.login()
                            ADAPTERS[device_id] = adapter
                            try:
                                MONITOR.poll_now(device_id)
                            except Exception:  # noqa: BLE001
                                pass
                            reuse_ok = True
                        except Exception as exc:  # noqa: BLE001
                            reuse_err = str(exc)
                    if reuse_ok:
                        success += 1
                        entry.update({
                            "ok": True,
                            "token_masked": masked,
                            "rotated": False,
                            "verified": True,
                            "output": "already_configured",
                        })
                        results.append(entry)
                        continue
                    logger.info("设备 %s 现有 Token 验证未通过（%s），尝试重新下发", device_id, reuse_err or "未启用")

                # 情况 2：优先走插件 HTTP 注册接口（默认无 Token 时开放；轮换携带当前 Token）；
                # 失败时回退 SSH 写入 uci（兼容旧版插件或 HTTP 注册被拒的场景）。
                output_text = ""
                method = ""
                http_err: InstallError | None = None
                try:
                    reg = http_register_plugin_token(base_url, token, current if current else "")
                    method = "http"
                    output_text = "http_register" + ("_rotated" if reg.get("rotated") else "")
                except InstallError as exc:
                    http_err = exc
                    if not password.strip():
                        raise InstallError(
                            f"HTTP 注册失败（{exc}），且设备未配置连接密钥，无法回退 SSH 下发",
                            code=exc.code,
                            output=exc.output,
                        ) from exc
                    if not host:
                        raise InstallError(
                            f"HTTP 注册失败（{exc}），且设备缺少网关 IP，无法回退 SSH 下发",
                            code=exc.code,
                            output=exc.output,
                        ) from exc
                    logger.info("设备 %s HTTP 注册失败（%s），回退 SSH 下发", device_id, exc)
                    push_result = push_plugin_token(host, username, password, token)
                    method = "ssh"
                    output_text = str(push_result.get("output") or "ssh_push")

                try:
                    update_device_env({token_env_name(device_id): token})
                except Exception as exc:  # noqa: BLE001
                    raise InstallError(f"Token 已写入路由器（{method}），但保存到 NAS 环境文件失败：{exc}", code="token_save_failed") from exc
                os.environ[token_env_name(device_id)] = token
                device["token"] = token
                if device.get("enabled", True):
                    ADAPTERS[device_id] = create_adapter(device)

                verified = False
                verify_error = ""
                try:
                    adapter = ADAPTERS.get(device_id) or create_adapter(device)
                    if hasattr(adapter, "login"):
                        adapter.login()
                    verified = True
                    try:
                        MONITOR.poll_now(device_id)
                    except Exception:  # noqa: BLE001
                        pass
                except Exception as exc:  # noqa: BLE001
                    verify_error = str(exc)

                entry.update({
                    "ok": verified,
                    "token_masked": masked,
                    "rotated": bool(rotate or not current),
                    "verified": verified,
                    "method": method,
                    "output": output_text[-1000:],
                })
                if verified:
                    success += 1
                else:
                    failed += 1
                    entry["error"] = f"Token 已下发但管理端验证失败：{verify_error}"
            except InstallError as exc:
                failed += 1
                entry.update({"ok": False, "error": str(exc), "code": exc.code, "output": (exc.output or "")[-1500:]})
            except Exception as exc:  # noqa: BLE001
                logger.exception("issue token error %s", device_id)
                failed += 1
                entry.update({"ok": False, "error": str(exc), "code": "error"})
            results.append(entry)

        STORE.append("audit", {
            "device_id": "*",
            "action": "issue_api_token",
            "params": {
                "device_ids": [r["device_id"] for r in results],
                "rotate": rotate,
                "success": success,
                "failed": failed,
            },
            "source": "web",
            "status": "success" if failed == 0 else ("partial" if success else "failed"),
        })
        self._json(200, {"ok": True, "results": results, "success": success, "failed": failed})

    @staticmethod
    def _validate_wifi_profiles(body: dict) -> list[dict[str, object]]:
        allowed_enc = {"none", "psk", "psk2", "psk-mixed", "sae", "sae-mixed"}
        enc_alias = {
            "open": "none", "off": "none", "wpa2": "psk2", "wpa3": "sae",
            "wpa2/wpa3": "sae-mixed", "wpa2+wpa3": "sae-mixed", "psk2+sae": "sae-mixed",
        }

        def truthy(value: object) -> bool:
            if isinstance(value, bool):
                return value
            return str(value or "").strip().lower() in {"1", "true", "on", "yes", "开启"}

        raw_profiles: list[tuple[str, dict]] = []
        for key, band in (("wifi_24", "2.4G"), ("wifi_5", "5G")):
            item = body.get(key)
            if isinstance(item, dict) and item.get("enabled", True) is not False:
                raw_profiles.append((band, item))
        if isinstance(body.get("profiles"), list):
            for item in body["profiles"]:
                if isinstance(item, dict) and item.get("enabled", True) is not False:
                    raw_profiles.append((str(item.get("band") or "").strip(), item))
        smart_flag = truthy(body.get("smart_connect"))
        if smart_flag and not raw_profiles:
            raw_profiles.append(("both", {
                "band": "both",
                "ssid": body.get("ssid"),
                "encryption": body.get("encryption"),
                "key": body.get("key"),
            }))
        if not raw_profiles:
            raise ValueError("至少填写 2.4G 或 5G 一组 Wi-Fi 配置")

        unified_declared = smart_flag or any(
            truthy(item.get("smart_connect")) or band.strip().lower() in {"both", "all", "dual", "双频合一"}
            for band, item in raw_profiles
        )
        if unified_declared and len(raw_profiles) != 1:
            raise ValueError("双频合一模式只能提交一套统一的 2.4G / 5G SSID、加密与密码配置")

        profiles: list[dict[str, object]] = []
        seen_bands: set[str] = set()
        for fallback_band, item in raw_profiles:
            unified_item = unified_declared
            if unified_item:
                band = "both"
                label = "双频合一"
            else:
                band = str(item.get("band") or fallback_band).strip().upper()
                if band == "2.4G":
                    band = "2.4G"
                elif band == "5G":
                    band = "5G"
                else:
                    raise ValueError("频段仅支持 2.4G / 5G")
                label = band
            if band in seen_bands:
                raise ValueError(f"频段 {band} 配置重复")
            seen_bands.add(band)
            ssid = str(item.get("ssid") or "").strip()
            if not ssid:
                raise ValueError(f"{label} Wi-Fi 名称不能为空")
            if len(ssid) > 32 or len(ssid.encode("utf-8")) > 32:
                raise ValueError(f"{label} Wi-Fi 名称不能超过 32 字节")
            if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in ssid):
                raise ValueError(f"{label} Wi-Fi 名称不能包含控制字符")
            raw_enc = str(item.get("encryption") or "psk2").strip().lower()
            encryption = enc_alias.get(raw_enc, raw_enc)
            if encryption not in allowed_enc:
                raise ValueError(f"{label} 不支持的加密方式：{raw_enc}（可选 none/psk/psk2/psk-mixed/sae/sae-mixed）")
            key = "" if item.get("key") is None else str(item.get("key"))
            if encryption == "none":
                key = ""
            else:
                if len(key) < 8 or len(key) > 63:
                    raise ValueError(f"{label} Wi-Fi 密码长度必须在 8-63 个字符之间")
                if any(ord(ch) < 32 or ord(ch) > 126 for ch in key):
                    raise ValueError(f"{label} Wi-Fi 密码只能包含可打印 ASCII 字符")
            profile: dict[str, object] = {"band": band, "ssid": ssid, "encryption": encryption, "key": key}
            if unified_item:
                profile["smart_connect"] = True
            profiles.append(profile)
        return profiles

    def _handle_wifi_batch(self, body: dict) -> None:
        body = body or {}
        try:
            profiles = self._validate_wifi_profiles(body)
        except ValueError as exc:
            self._json(400, {"ok": False, "error": str(exc)})
            return
        wanted = body.get("device_ids")
        ids = [str(i) for i in wanted if str(i)] if isinstance(wanted, list) else []
        devices = list(CONFIG.get("devices", []))
        if ids:
            wanted_set = set(ids)
            targets = [d for d in devices if str(d.get("id", "")) in wanted_set and d.get("enabled", True)]
        else:
            targets = [d for d in devices if d.get("enabled", True)]
        if not targets:
            self._json(400, {"ok": False, "error": "没有可下发 Wi-Fi 配置的设备，请先勾选或添加已注册设备"})
            return

        nas_profile = None
        if len(profiles) == 1 and profiles[0].get("smart_connect"):
            nas_profile = profiles[0]
        else:
            nas_profile = next((p for p in profiles if str(p.get("band")) == "2.4G"), None)
        nas_wifi_plan = _prepare_nas_wifi_profile(targets, nas_profile) if nas_profile else None
        if nas_wifi_plan and nas_wifi_plan.get("gateway_ids"):
            gw_ids = set(nas_wifi_plan["gateway_ids"])
            targets = sorted(targets, key=lambda d: 0 if str(d.get("id") or "") in gw_ids else 1)

        def run_profile_action(adapter, profile: dict, device: dict | None = None) -> tuple[dict, dict]:
            unified = bool(profile.get("smart_connect"))
            band_label = "2.4G / 5G（双频合一）" if unified else str(profile["band"])
            band_entry: dict[str, object] = {
                "band": band_label,
                "ssid": profile["ssid"],
                "encryption": profile["encryption"],
            }
            params: dict[str, object] = {
                "ssid": profile["ssid"],
                "encryption": profile["encryption"],
            }
            if unified:
                params["smart_connect"] = True
            else:
                params["band"] = profile["band"]
            if profile["encryption"] != "none":
                params["key"] = profile["key"]
            between_waits: list[dict] = []
            try:
                if unified and hasattr(adapter, "set_wifi_unified"):
                    cb = None
                    if (
                        device is not None
                        and nas_wifi_plan
                        and str(device.get("id", "")) in nas_wifi_plan.get("gateway_ids", [])
                    ):
                        def _between_cb(dev=device) -> None:
                            w = _wait_for_nas_wifi_reconnect(nas_wifi_plan, dev, timeout=30.0)
                            if w:
                                between_waits.append(w)
                        cb = _between_cb
                    res = _call_set_wifi_unified(adapter, params, cb)
                elif hasattr(adapter, "set_wifi"):
                    res = adapter.set_wifi(params)
                else:
                    res = adapter.perform("set_wifi", params)
                band_entry["ok"] = True
                band_entry["result"] = self._summarize_result(res)
            except Exception as exc:  # noqa: BLE001
                band_entry["ok"] = False
                band_entry["error"] = str(exc)
            if between_waits:
                band_entry["nas_wifi_wait"] = between_waits[-1]
            return band_entry, params

        results: list[dict] = []
        success = 0
        failed = 0
        for device in targets:
            device_id = str(device.get("id", ""))
            name = str(device.get("name") or device_id)
            entry: dict[str, object] = {"device_id": device_id, "name": name, "bands": []}
            adapter = ADAPTERS.get(device_id)
            if adapter is None and device.get("enabled", True):
                try:
                    adapter = create_adapter(device)
                    ADAPTERS[device_id] = adapter
                except Exception as exc:  # noqa: BLE001
                    adapter = None
                    entry["error"] = str(exc)
            if adapter is None:
                failed += 1
                entry.update({"ok": False, "error": entry.get("error") or "设备适配器不可用"})
                results.append(entry)
                continue
            if not str(device.get("token") or "").strip():
                failed += 1
                entry.update({"ok": False, "error": "设备尚未下发 API Token，请先在接入页一键下发 Token"})
                results.append(entry)
                continue

            band_results: list[dict] = []
            for profile in profiles:
                band_entry, _params = run_profile_action(adapter, profile, device)
                band_results.append(band_entry)

            all_ok = all(bool(b.get("ok")) for b in band_results)
            if nas_wifi_plan and device_id in nas_wifi_plan.get("gateway_ids", []):
                wait_info = _wait_for_nas_wifi_reconnect(nas_wifi_plan, device)
                if wait_info:
                    entry["nas_wifi_wait"] = wait_info
                    if not all_ok and wait_info.get("connected"):
                        # 无线网关切换 SSID 后 NAS 会短暂掉线；重连后对失败频段重试一次。
                        for idx, profile in enumerate(profiles):
                            if band_results[idx].get("ok"):
                                continue
                            retry_entry, _ = run_profile_action(adapter, profile, device)
                            retry_entry["retried_after_wifi_reconnect"] = True
                            band_results[idx] = retry_entry
                        all_ok = all(bool(b.get("ok")) for b in band_results)

            entry["bands"] = band_results
            entry["ok"] = all_ok
            if all_ok:
                success += 1
            else:
                failed += 1
                entry["error"] = "；".join(f"{b['band']}：{b.get('error')}" for b in band_results if not b.get("ok"))
            results.append(entry)

        nas_wifi_summary = None
        if nas_wifi_plan:
            nas_wifi_summary = {
                k: nas_wifi_plan.get(k)
                for k in ("updated", "device", "connection", "ssid", "old_ssid", "verified_ssid", "warnings")
                if nas_wifi_plan.get(k) not in (None, "", [])
            }
        STORE.append("audit", {
            "device_id": "*",
            "action": "wifi_batch_push",
            "params": {
                "device_ids": [r["device_id"] for r in results],
                "profiles": [
                    {
                        "band": p["band"],
                        "ssid": p["ssid"],
                        "encryption": p["encryption"],
                        **({"smart_connect": True} if p.get("smart_connect") else {}),
                    }
                    for p in profiles
                ],
                "success": success,
                "failed": failed,
                **({"nas_wifi": nas_wifi_summary} if nas_wifi_summary else {}),
            },
            "source": "web",
            "status": "success" if failed == 0 else ("partial" if success else "failed"),
        })
        payload: dict[str, object] = {"ok": True, "results": results, "success": success, "failed": failed}
        if nas_wifi_summary:
            payload["nas_wifi"] = nas_wifi_summary
        self._json(200, payload)

    def _handle_update_plugin_batch(self, body: dict) -> None:
        body = body or {}
        repo_raw = str(body.get("repo") or CONFIG.get("update_repo") or "").strip()
        try:
            repo = parse_repo_spec(repo_raw)
        except InstallError as exc:
            repo = "TZYLXS/opmanager"
        resolver_holder: dict[str, RepoPackageResolver | None] = {"resolver": None}

        def selector(arch: str, package_manager: str):
            # 默认优先使用 FPK 内置的 router-packages（1.3.7 四架构 ipk/apk 八包齐全），不依赖 GitHub。
            try:
                pkg, version = _package_path(arch, package_manager)
                return pkg, version, f"使用 NAS 应用内置插件包 {pkg.name}（版本 {version}）"
            except InstallError as builtin_exc:
                try:
                    if resolver_holder["resolver"] is None:
                        resolver = RepoPackageResolver(repo)
                        resolver._load_release()
                        resolver_holder["resolver"] = resolver
                    pkg, version = resolver_holder["resolver"].get(arch, package_manager)
                    return pkg, version, (
                        f"应用内置包不可用（{builtin_exc}），已从更新源 {repo} 下载匹配插件包 "
                        f"{pkg.name}（版本 {version}）"
                    )
                except InstallError as repo_exc:
                    raise InstallError(
                        f"应用内置插件包不可用（{builtin_exc}），更新源 {repo} 也不可用（{repo_exc}）",
                        code=repo_exc.code,
                        output=repo_exc.output,
                    ) from repo_exc

        self._handle_batch_install(
            body,
            package_selector=selector,
            audit_action="update_plugin_batch",
            extra_params={"repo": repo, "source": "builtin_first"},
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

    def _handle_packages_all(self) -> None:
        devices = [
            d for d in CONFIG.get("devices", [])
            if isinstance(d, dict) and d.get("enabled", True)
        ]
        if not devices:
            self._json(404, {"ok": False, "error": "没有可用设备"})
            return

        def fetch(device: dict) -> dict:
            did = str(device.get("id") or "")
            name = str(device.get("name") or did)
            entry: dict[str, object] = {
                "device_id": did,
                "device_name": name,
                "ok": False,
                "manager": "",
                "count": 0,
                "packages": [],
            }
            adapter = ADAPTERS.get(did)
            if not adapter:
                try:
                    adapter = create_adapter(device)
                    ADAPTERS[did] = adapter
                except Exception as exc:  # noqa: BLE001
                    entry["error"] = f"设备适配器不可用：{exc}"
                    return entry
            try:
                result = adapter.list_packages() or {}
                raw_items = result.get("packages") if isinstance(result, dict) else []
                snap = MONITOR.latest(did) or {}
                device_arch = str(
                    ((snap.get("data") or {}).get("device") or {}).get("arch") or ""
                ).strip()
                items: list[dict] = []
                for pkg in raw_items if isinstance(raw_items, list) else []:
                    if not isinstance(pkg, dict):
                        continue
                    item = dict(pkg)
                    if not item.get("arch") and device_arch:
                        item["arch"] = device_arch
                        item["arch_inferred"] = True
                    item["device_id"] = did
                    item["device_name"] = name
                    items.append(item)
                entry.update({
                    "ok": True,
                    "manager": str(result.get("manager") or result.get("package_manager") or ""),
                    "count": len(items),
                    "packages": items,
                })
            except Exception as exc:  # noqa: BLE001
                entry["error"] = str(exc)
            return entry

        pool = ThreadPoolExecutor(max_workers=min(8, len(devices)))
        futures = [pool.submit(fetch, d) for d in devices]
        deadline = time.time() + 12.0
        results: list[dict] = []
        try:
            for fut, device in zip(futures, devices):
                did = str(device.get("id") or "")
                name = str(device.get("name") or did)
                remaining = max(0.05, deadline - time.time())
                try:
                    results.append(fut.result(timeout=remaining))
                except Exception as exc:  # noqa: BLE001
                    reason = "读取超时" if exc.__class__.__name__ == "TimeoutError" else str(exc)
                    results.append({
                        "device_id": did,
                        "device_name": name,
                        "ok": False,
                        "manager": "",
                        "count": 0,
                        "packages": [],
                        "error": reason,
                    })
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        all_packages: list[dict] = []
        device_info: list[dict] = []
        device_errors: list[dict] = []
        managers: list[str] = []
        for res in results:
            pkgs = res.pop("packages", []) or []
            all_packages.extend(pkgs)
            info = {
                "device_id": res.get("device_id"),
                "device_name": res.get("device_name"),
                "ok": bool(res.get("ok")),
                "manager": res.get("manager") or "",
                "count": res.get("count", len(pkgs)),
            }
            if not res.get("ok"):
                info["error"] = res.get("error") or "读取失败"
                device_errors.append({
                    "device_id": res.get("device_id"),
                    "device_name": res.get("device_name"),
                    "error": res.get("error") or "读取失败",
                })
            elif info["manager"] and info["manager"] not in managers:
                managers.append(info["manager"])
            device_info.append(info)

        self._json(200, {
            "ok": True,
            "scope": "all",
            "device_count": len(devices),
            "manager": " / ".join(managers) if managers else "-",
            "count": len(all_packages),
            "packages": all_packages,
            "devices": device_info,
            "device_errors": device_errors,
        })

    def _handle_package_store_install(self, body: dict) -> None:
        body = body or {}
        raw_name = str(body.get("name") or "").strip()
        if not raw_name or not STORE_PACKAGE_NAME_RE.match(raw_name):
            self._json(400, {"ok": False, "error": "应用包名不合法"})
            return
        names: list[str] = [raw_name]
        raw_aliases = body.get("aliases")
        if isinstance(raw_aliases, list):
            for item in raw_aliases:
                candidate = str(item or "").strip()
                if candidate and STORE_PACKAGE_NAME_RE.match(candidate) and candidate not in names:
                    names.append(candidate)
        feeds: list[str] = []
        raw_feed_tokens: list[str] = []
        if body.get("feed"):
            raw_feed_tokens.append(str(body.get("feed") or ""))
        if body.get("feeds"):
            raw_feed_tokens.extend(re.split(r"[;,\s]+", str(body.get("feeds") or "")))
        for token in raw_feed_tokens:
            token = token.strip()
            if token and token in STORE_DEFAULT_FEEDS and token not in feeds:
                feeds.append(token)
        for token in STORE_DEFAULT_FEEDS:
            if token not in feeds:
                feeds.append(token)
        wanted = body.get("device_ids")
        ids = [str(i) for i in wanted if str(i)] if isinstance(wanted, list) else []
        if not ids:
            self._json(400, {"ok": False, "error": "请至少勾选一台路由器"})
            return
        wanted_set = set(ids)
        devices = CONFIG.get("devices", [])
        targets = [d for d in devices if str(d.get("id", "")) in wanted_set and d.get("enabled", True)]
        if not targets:
            self._json(400, {"ok": False, "error": "所选设备不存在或未启用"})
            return
        results: list[dict] = []
        download_cache: dict[str, bytes] = {}
        for device in targets:
            device_id = str(device.get("id", ""))
            entry: dict[str, object] = {
                "device_id": device_id,
                "name": device.get("name") or device_id,
                "ok": False,
            }
            adapter = ADAPTERS.get(device_id)
            if not adapter or not hasattr(adapter, "install_package"):
                entry["error"] = "设备不存在、未启用或适配器不支持安装应用"
                results.append(entry)
                continue
            snap = MONITOR.latest(device_id) or {}
            snap_data = snap.get("data") if isinstance(snap, dict) else {}
            if not isinstance(snap_data, dict) or not snap_data:
                entry["error"] = "设备尚未采集到状态，请先点击“立即巡检”后重试"
                results.append(entry)
                continue
            release, arch = _store_device_release_arch(snap_data)
            if not release or not arch:
                entry["error"] = "无法识别设备 OpenWrt 版本或 CPU 架构，无法自动匹配安装包"
                results.append(entry)
                continue
            try:
                live = adapter.list_packages() or {}
            except AuthError as exc:
                entry["error"] = str(exc)
                results.append(entry)
                continue
            except AdapterError as exc:
                entry["error"] = f"读取设备软件包管理器失败：{exc}"
                results.append(entry)
                continue
            except Exception as exc:  # noqa: BLE001
                entry["error"] = f"读取设备软件包管理器失败：{exc}"
                results.append(entry)
                continue
            manager = str(live.get("manager") or live.get("package_manager") or "").strip().lower()
            if manager not in {"opkg", "apk"}:
                entry["error"] = (
                    "梅林设备请通过软件中心或手动上传插件安装，不支持 OpenWRT 软件源自动安装"
                    if manager == "merlin" else
                    f"设备未提供可用的 opkg/apk 包管理器（当前：{manager or '未知'}）"
                )
                results.append(entry)
                continue
            installed_names = {
                str(p.get("name") or "").strip()
                for p in (live.get("packages") or [])
                if isinstance(p, dict) and p.get("name")
            }
            already = next((n for n in names if n in installed_names), None)
            if already:
                entry.update({
                    "ok": True,
                    "result": {
                        "already_installed": True,
                        "installed": True,
                        "package": already,
                        "manager": manager,
                        "output": f"{already} 已安装，无需重复安装",
                    },
                })
                results.append(entry)
                continue
            try:
                pkg_info = _store_resolve_package(names, feeds, release, arch, manager)
                cache_key = str(pkg_info["url"])
                data = download_cache.get(cache_key)
                if data is None:
                    data = _store_download_package(pkg_info)
                    download_cache[cache_key] = data
                MONITOR.pause(device_id)
                try:
                    res = adapter.install_package(str(pkg_info["filename"]), data)
                finally:
                    MONITOR.resume(device_id)
                merged = dict(res) if isinstance(res, dict) else {"value": res}
                merged.update({
                    "package": pkg_info["name"],
                    "version": pkg_info["version"],
                    "feed": pkg_info["feed"],
                    "release": release,
                    "arch": arch,
                    "filename": pkg_info["filename"],
                    "manager": manager,
                    "source_url": pkg_info["url"],
                })
                entry.update({"ok": True, "result": merged})
            except AuthError as exc:
                entry["error"] = str(exc)
            except AdapterError as exc:
                entry["error"] = str(exc)
            except Exception as exc:  # noqa: BLE001
                entry["error"] = str(exc)
            results.append(entry)

        success = sum(1 for r in results if r.get("ok"))
        failed = len(results) - success
        STORE.append("audit", {
            "device_id": "*",
            "action": "store_install_package",
            "params": {
                "name": raw_name,
                "device_ids": [r["device_id"] for r in results],
                "success": success,
                "failed": failed,
            },
            "source": "web",
            "status": "success" if results and failed == 0 else ("partial" if success else "failed"),
        })
        self._json(200, {
            "ok": True,
            "name": raw_name,
            "results": results,
            "success": success,
            "failed": failed,
        })

    def _handle_package_uninstall(self, body: dict) -> None:
        body = body or {}
        device_id = str(body.get("device_id") or self._device_id(self._query()) or "").strip()
        name = str(body.get("name") or "").strip()
        if not device_id:
            self._json(400, {"ok": False, "error": "缺少设备 ID"})
            return
        if not name:
            self._json(400, {"ok": False, "error": "缺少应用包名"})
            return
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9+._-]{0,127}$", name):
            self._json(400, {"ok": False, "error": "应用包名不合法"})
            return
        device = next(
            (d for d in CONFIG.get("devices", []) if str(d.get("id")) == device_id),
            None,
        )
        if not device:
            self._json(404, {"ok": False, "error": "设备不存在或未启用"})
            return
        adapter = ADAPTERS.get(device_id)
        if not adapter:
            self._json(404, {"ok": False, "error": "设备不存在或未启用"})
            return
        if not hasattr(adapter, "remove_package"):
            self._json(501, {"ok": False, "code": "unsupported", "error": "当前设备适配器不支持删除应用"})
            return
        MONITOR.pause(device_id)
        try:
            result = adapter.remove_package(name)
        except AuthError as exc:
            self._json(401, {"ok": False, "code": "auth_error", "error": str(exc)})
            return
        except AdapterError as exc:
            self._json(502, {"ok": False, "code": getattr(exc, "code", "remove_failed"), "error": str(exc)})
            return
        except Exception as exc:  # noqa: BLE001
            self._json(500, {"ok": False, "error": str(exc)})
            return
        finally:
            MONITOR.resume(device_id)
        STORE.append("audit", {
            "device_id": device_id,
            "action": "remove_package",
            "params": {"name": name},
            "source": "web",
            "status": "success",
        })
        self._json(200, {
            "ok": True,
            "device_id": device_id,
            "device_name": device.get("name") or device_id,
            "name": name,
            "result": result,
        })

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

    def _plugin_traffic_device(self, info: dict) -> dict | None:
        """按插件上报的节点身份匹配管理端已登记设备。"""
        ident = _normalize_bridge_identity(info.get("id") or info.get("bridge_id"))
        mac = str(info.get("lan_mac") or "").strip().upper()
        if not ident and mac:
            ident = _normalize_bridge_identity(mac)
        devices = [d for d in CONFIG.get("devices", []) if isinstance(d, dict)]
        if ident:
            for device in devices:
                if _device_bridge_identity(device) == ident:
                    return device
        if mac:
            for device in devices:
                if str(device.get("lan_mac") or "").strip().upper() == mac:
                    return device
        return None

    @staticmethod
    def _plugin_request_token(headers) -> str:
        token = str(headers.get("X-Agent-Token") or "").strip()
        if token:
            return token
        auth = str(headers.get("Authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return ""

    @staticmethod
    def _plugin_auth_ok(token: str, device: dict) -> bool:
        device_id = str(device.get("id") or "")
        expected = str(device.get("token") or os.environ.get(token_env_name(device_id)) or "").strip()
        if not expected or not token:
            return False
        return secrets.compare_digest(token, expected)

    def _handle_traffic_backup_get(self, query: dict[str, str]) -> None:
        token = self._plugin_request_token(self.headers)
        if not token:
            self._json(401, {"ok": False, "code": "unauthorized", "error": "invalid token"})
            return
        info = {
            "id": query.get("bridge_id") or query.get("id") or "",
            "lan_mac": query.get("lan_mac") or "",
        }
        device = self._plugin_traffic_device(info)
        if device is None:
            self._json(404, {"ok": False, "code": "device_not_found", "error": "未找到对应设备"})
            return
        if not self._plugin_auth_ok(token, device):
            self._json(401, {"ok": False, "code": "unauthorized", "error": "invalid token"})
            return
        device_id = str(device.get("id") or "")
        saved = STORE.load_state(f"plugin-traffic-{device_id}") or {}
        clients = saved.get("clients") if isinstance(saved.get("clients"), dict) else {}
        if not saved or not clients:
            self._json(200, {"ok": True, "found": False, "device_id": device_id})
            return
        self._json(200, {
            "ok": True,
            "found": True,
            "device_id": device_id,
            "traffic": {
                "version": int(saved.get("version") or 1),
                "week_start": saved.get("week_start"),
                "updated_at": saved.get("updated_at"),
                "clients": clients,
            },
        })

    def _handle_traffic_backup_post(self, body: dict) -> None:
        token = self._plugin_request_token(self.headers)
        if not token:
            self._json(401, {"ok": False, "code": "unauthorized", "error": "invalid token"})
            return
        body = body or {}
        raw_info = body.get("identity")
        info = raw_info if isinstance(raw_info, dict) else {}
        if not info:
            info = {
                "id": body.get("bridge_id") or body.get("id") or "",
                "lan_mac": body.get("lan_mac") or "",
            }
        device = self._plugin_traffic_device(info)
        if device is None:
            self._json(404, {"ok": False, "code": "device_not_found", "error": "未找到对应设备"})
            return
        if not self._plugin_auth_ok(token, device):
            self._json(401, {"ok": False, "code": "unauthorized", "error": "invalid token"})
            return
        incoming = body.get("traffic")
        if not isinstance(incoming, dict):
            incoming = body.get("state") if isinstance(body.get("state"), dict) else {}
        if not isinstance(incoming.get("clients"), dict):
            self._json(400, {"ok": False, "code": "invalid_traffic", "error": "缺少 traffic.clients 对象"})
            return
        device_id = str(device.get("id") or "")
        state_name = f"plugin-traffic-{device_id}"
        existing = STORE.load_state(state_name) or {}
        try:
            incoming_week = int(incoming.get("week_start") or 0)
        except (TypeError, ValueError):
            incoming_week = 0
        try:
            existing_week = int(existing.get("week_start") or 0)
        except (TypeError, ValueError):
            existing_week = 0
        if existing_week and incoming_week and incoming_week < existing_week:
            # 旧周数据迟到了，不覆盖更新周次备份。
            incoming_week = existing_week
            stale = True
        else:
            stale = False
        old_clients = existing.get("clients") if isinstance(existing.get("clients"), dict) else {}
        new_clients = incoming.get("clients") if isinstance(incoming.get("clients"), dict) else {}
        merged_clients: dict[str, dict] = {}
        if stale:
            new_clients = old_clients
        if existing_week and incoming_week and incoming_week > existing_week:
            sources = (new_clients,)
        else:
            sources = (old_clients, new_clients)
        for source in sources:
            for mac, item in source.items():
                if not isinstance(item, dict):
                    continue
                key = str(mac or "").strip().upper()
                if not key:
                    continue
                try:
                    rx = int(item.get("rx_bytes") or 0)
                    tx = int(item.get("tx_bytes") or 0)
                    seen = int(item.get("last_seen") or 0)
                except (TypeError, ValueError):
                    rx = tx = seen = 0
                cur = merged_clients.setdefault(key, {"rx_bytes": 0, "tx_bytes": 0, "last_seen": 0})
                cur["rx_bytes"] = max(int(cur.get("rx_bytes") or 0), max(0, rx))
                cur["tx_bytes"] = max(int(cur.get("tx_bytes") or 0), max(0, tx))
                cur["last_seen"] = max(int(cur.get("last_seen") or 0), max(0, seen))
        now_epoch = int(time.time())
        try:
            incoming_updated = int(incoming.get("updated_at") or 0)
        except (TypeError, ValueError):
            incoming_updated = 0
        try:
            existing_updated = int(existing.get("updated_at") or 0)
        except (TypeError, ValueError):
            existing_updated = 0
        week_start = incoming_week or existing_week
        updated_at = max(incoming_updated, existing_updated, now_epoch)
        state = {
            "ok": True,
            "file": "plugin-push",
            "file_bytes": 0,
            "max_bytes": 300000,
            "version": 1,
            "week_start": week_start,
            "updated_at": updated_at,
            "now": now_epoch,
            "server_tz": "+08:00",
            "clients": merged_clients,
            "source": "plugin-push",
            "synced_at": now_iso(),
        }
        try:
            STORE.save_state(state_name, state)
            if REPORT_MANAGER:
                REPORT_MANAGER.sync_plugin_traffic(device_id, state)
        except Exception as exc:  # noqa: BLE001
            self._json(500, {"ok": False, "error": f"保存流量备份失败：{exc}"})
            return
        if not existing or existing_week != week_start:
            logger.info("插件流量回写已保存：%s（%s）week_start=%s clients=%d",
                        device_id, device.get("name") or device_id, week_start, len(merged_clients))
        self._json(200, {
            "ok": True,
            "device_id": device_id,
            "name": device.get("name") or device_id,
            "saved": True,
            "week_start": week_start,
            "updated_at": updated_at,
            "client_count": len(merged_clients),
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
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(content)

    def _bridge_ensure_token(self, device: dict) -> str:
        """取得种子设备的插件 token；没有时尝试通过 SSH 读取路由器上的插件配置。"""
        device_id = str(device.get("id", ""))
        token = str(device.get("token") or "").strip()
        if token:
            return token
        password = str(device.get("password") or "")
        if not password.strip():
            raise BridgeError(
                "该设备缺少 API Token 且未配置连接密钥；请先填写连接密钥并保存，或先一键安装插件",
                code="bridge_no_token",
            )
        host = gateway_host_from_base_url(str(device.get("base_url") or ""))
        if not host:
            raise BridgeError("设备缺少网关 IP，无法读取插件配置", code="bridge_invalid_url")
        username = str(device.get("username") or "root").strip() or "root"
        try:
            token = read_plugin_token(host, username, password)
        except InstallError as exc:
            raise BridgeError(f"设备缺少 API Token，读取路由器插件配置失败：{exc}", code="bridge_token_read_failed") from exc
        if not token:
            raise BridgeError(
                "路由器上未找到插件 token（/etc/config/openwrt_manager）。请先在接入页点击“一键下发 API Token”，或先一键安装插件并下发 Token",
                code="bridge_no_token",
            )
        try:
            update_device_env({token_env_name(device_id): token})
        except Exception as exc:  # noqa: BLE001
            raise BridgeError(f"保存 API Token 到设备环境文件失败：{exc}", code="bridge_save_failed") from exc
        device["token"] = token
        os.environ[token_env_name(device_id)] = token
        if device.get("enabled", True):
            try:
                ADAPTERS[device_id] = create_adapter(device)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Bridge 读取 token 后重建适配器失败 %s: %s", device_id, exc)
        logger.info("Bridge 从路由器读取到设备 %s 的插件 token", device_id)
        return token

    def _bridge_register_peers(self, token: str, peers: list[dict]) -> tuple[list[dict], int, int, int]:
        existing_devices = list(CONFIG.get("devices", []))
        used_ids = {str(d.get("id", "")) for d in existing_devices}
        by_url: dict[str, dict] = {}
        by_identity: dict[str, dict] = {}
        for item in existing_devices:
            try:
                by_url[normalize_base_url(str(item.get("base_url") or ""))] = item
            except ValueError:
                pass
            ident = _device_bridge_identity(item)
            if ident:
                by_identity[ident] = item
        records: list[dict] = []
        env_updates: dict[str, str] = {}
        applied: list[tuple[str, dict[str, object], str]] = []
        results: list[dict] = []
        for line_no, node in enumerate(peers, start=1):
            try:
                base_url = normalize_base_url(str(node.get("base_url") or node.get("lan_ip") or ""))
                ip = gateway_host_from_base_url(base_url) or str(node.get("lan_ip") or "")
                bridge_id = _bridge_node_identity(node)
                existing = by_url.get(base_url)
                match_source = "url" if existing is not None else ""
                if existing is None and bridge_id:
                    existing = by_identity.get(bridge_id)
                    if existing is not None:
                        match_source = "identity"
                previous_base_url = str((existing or {}).get("base_url") or "")
                if existing is not None:
                    device_id = str(existing.get("id", ""))
                    action = "updated"
                    existing_name = str(existing.get("name") or "").strip()
                    auto_note = str(existing.get("note") or "") == "Bridge 自动发现"
                    node_names = {
                        str(node.get(k) or "").strip()
                        for k in ("name", "hostname")
                        if str(node.get(k) or "").strip()
                    }
                    auto_named = (
                        not existing_name
                        or existing_name in node_names
                        or bool(GENERIC_DEVICE_NAME_RE.match(existing_name))
                    )
                    if auto_note and auto_named:
                        name = friendly_bridge_name(node) or existing_name or f"路由器-{ip}"
                    else:
                        name = existing_name or friendly_bridge_name(node) or f"路由器-{ip}"
                    username = str(existing.get("username") or "root").strip() or "root"
                    enabled = bool(existing.get("enabled", True))
                    note = str(existing.get("note") or "Bridge 自动发现")
                else:
                    slug = re.sub(r"[^a-zA-Z0-9]+", "-", ip).strip("-").lower() or f"peer-{line_no}"
                    base_id = f"router-{slug}"
                    device_id = base_id
                    suffix = 2
                    while device_id in used_ids:
                        device_id = f"{base_id}-{suffix}"
                        suffix += 1
                    action = "added"
                    name = friendly_bridge_name(node) or f"路由器-{ip}"
                    username = "root"
                    enabled = True
                    note = "Bridge 自动发现"
                used_ids.add(device_id)
                record: dict[str, object] = {
                    "id": device_id,
                    "name": name[:64],
                    "adapter": "openwrt",
                    "base_url": base_url,
                    "username": username,
                    "enabled": enabled,
                    "note": note,
                    "bridge_id": bridge_id,
                    "lan_mac": str(node.get("lan_mac") or "").strip().upper(),
                }
                env_updates[token_env_name(device_id)] = token
                merged: dict[str, object] = dict(record)
                merged["token"] = token
                merged["password"] = str((existing or {}).get("password") or "")
                records.append(record)
                applied.append((device_id, merged, action))
                stored = {
                    **record,
                    "password": merged["password"],
                    "token": token,
                }
                by_url[base_url] = stored
                if bridge_id:
                    by_identity[bridge_id] = stored
                results.append({
                    "ok": True,
                    "action": action,
                    "id": device_id,
                    "name": name,
                    "gateway_ip": ip,
                    "base_url": base_url,
                    "matched_by": match_source,
                    "ip_changed": bool(match_source == "identity" and previous_base_url and previous_base_url != base_url),
                    "previous_base_url": previous_base_url if match_source == "identity" and previous_base_url != base_url else "",
                    "model": node.get("model") or "",
                    "soc": node.get("soc") or "",
                    "arch": node.get("arch") or "",
                    "agent_version": node.get("agent_version") or "",
                    "lan_ip": node.get("lan_ip") or ip,
                    "lan_mac": node.get("lan_mac") or "",
                    "bridge_id": bridge_id,
                })
            except Exception as exc:  # noqa: BLE001
                results.append({
                    "ok": False,
                    "name": node.get("name") or "",
                    "gateway_ip": node.get("lan_ip") or "",
                    "base_url": node.get("base_url") or "",
                    "error": str(exc),
                })

        if records:
            upsert_device_records(records)
            update_device_env(env_updates)
            for device_id, merged, _action in applied:
                target = next(
                    (d for d in CONFIG.get("devices", []) if str(d.get("id", "")) == device_id),
                    None,
                )
                if target is None:
                    target = {k: v for k, v in merged.items() if k not in {"password", "token"}}
                    target["password"] = merged.get("password", "")
                    target["token"] = token
                    CONFIG.setdefault("devices", []).append(target)
                else:
                    target.update({k: v for k, v in merged.items() if k not in {"password", "token"}})
                    target["token"] = token
                os.environ[token_env_name(device_id)] = token
                if target.get("enabled", True):
                    try:
                        ADAPTERS[device_id] = create_adapter(target)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("Bridge 注册后创建适配器失败 %s: %s", device_id, exc)
        added = sum(1 for r in results if r.get("ok") and r.get("action") == "added")
        updated = sum(1 for r in results if r.get("ok") and r.get("action") == "updated")
        failed = sum(1 for r in results if not r.get("ok"))
        return results, added, updated, failed

    def _handle_bridge_discover(self, body: dict) -> None:
        body = body or {}
        device_id = str(body.get("device_id") or "").strip()
        gateway_ip = str(body.get("gateway_ip") or "").strip()
        device = None
        if device_id:
            device = next(
                (d for d in CONFIG.get("devices", []) if str(d.get("id", "")) == device_id),
                None,
            )
        elif gateway_ip:
            try:
                wanted_url = normalize_base_url(gateway_ip)
            except ValueError as exc:
                self._json(400, {"ok": False, "code": "bridge_invalid_url", "error": str(exc)})
                return
            device = next(
                (d for d in CONFIG.get("devices", []) if str(d.get("base_url") or "") == wanted_url),
                None,
            )
        if device is None:
            self._json(404, {
                "ok": False,
                "code": "device_not_found",
                "error": "请先把种子路由器添加到设备列表，再执行 Bridge 发现",
            })
            return
        seed_id = str(device.get("id", ""))
        auto_raw = body.get("auto_register")
        auto_register = auto_raw if isinstance(auto_raw, bool) else str(auto_raw or "").strip().lower() in {"1", "true", "yes", "on"}
        try:
            max_depth = int(body.get("max_depth") or 3)
        except (TypeError, ValueError):
            max_depth = 3
        max_depth = max(0, min(max_depth, 4))
        try:
            max_nodes = int(body.get("max_nodes") or 32)
        except (TypeError, ValueError):
            max_nodes = 32
        max_nodes = max(1, min(max_nodes, 64))

        try:
            seed_base = normalize_base_url(str(device.get("base_url") or gateway_ip or ""))
        except ValueError as exc:
            self._json(400, {"ok": False, "code": "bridge_invalid_url", "error": str(exc)})
            return
        try:
            token = self._bridge_ensure_token(device)
        except BridgeError as exc:
            status = 400 if exc.code in {"bridge_no_token", "bridge_invalid_url"} else 502
            self._json(status, {"ok": False, "code": exc.code, "error": str(exc)})
            return

        try:
            discovered = discover_bridge(
                seed_base, token, max_depth=max_depth, max_nodes=max_nodes,
            )
        except BridgeError as exc:
            status = 400 if exc.code in {"bridge_invalid_url", "bridge_no_token"} else 502
            STORE.append("audit", {
                "device_id": seed_id,
                "action": "bridge_discover",
                "params": {"auto_register": auto_register, "max_depth": max_depth},
                "source": "web",
                "status": "failed",
                "error": str(exc),
            })
            self._json(status, {"ok": False, "code": exc.code, "error": str(exc)})
            return

        existing_by_url: dict[str, dict] = {}
        for item in CONFIG.get("devices", []):
            try:
                existing_by_url[normalize_base_url(str(item.get("base_url") or ""))] = item
            except ValueError:
                continue
        peer_entries: list[dict] = []
        for node in discovered["peers"]:
            peer_base = str(node.get("base_url") or "")
            existing = existing_by_url.get(peer_base)
            match_source = "url" if existing is not None else ""
            if existing is None:
                existing, match_source = _find_existing_bridge_device(node, CONFIG.get("devices", []))
            entry = dict(node)
            entry["gateway_ip"] = gateway_host_from_base_url(peer_base) or str(node.get("lan_ip") or "")
            entry["bridge_id"] = _bridge_node_identity(node)
            entry["existing"] = existing is not None
            entry["existing_match"] = match_source
            entry["existing_id"] = str((existing or {}).get("id") or "")
            entry["existing_name"] = str((existing or {}).get("name") or "")
            peer_entries.append(entry)

        results: list[dict] = []
        added = updated = failed = 0
        if auto_register and peer_entries:
            try:
                results, added, updated, failed = self._bridge_register_peers(token, peer_entries)
            except Exception as exc:  # noqa: BLE001
                self._json(500, {
                    "ok": False,
                    "code": "bridge_register_failed",
                    "error": f"Bridge 自动注册设备失败：{exc}",
                })
                return
        elif auto_register:
            results = []

        raw_seed = dict(discovered.get("seed") or {})
        seed_ident = _bridge_node_identity(raw_seed)
        seed_mac = str(raw_seed.get("lan_mac") or "").strip().upper()
        seed_info = dict(raw_seed)
        seed_info.update({
            "id": seed_id,
            "device_id": seed_id,
            "name": device.get("name") or seed_id,
            "base_url": seed_base,
            "bridge_id": seed_ident,
        })
        if seed_ident:
            old_ident = _normalize_bridge_identity(device.get("bridge_id"))
            old_mac = str(device.get("lan_mac") or "").strip().upper()
            if old_ident != seed_ident or old_mac != seed_mac:
                try:
                    update_device_record(seed_id, {"bridge_id": seed_ident, "lan_mac": seed_mac})
                    device["bridge_id"] = seed_ident
                    device["lan_mac"] = seed_mac
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Bridge 记录种子设备身份失败 %s: %s", seed_id, exc)
        STORE.append("audit", {
            "device_id": seed_id,
            "action": "bridge_auto_register" if auto_register else "bridge_discover",
            "params": {
                "seed": seed_id,
                "discovered": len(peer_entries),
                "added": added,
                "updated": updated,
                "failed": failed,
                "scanned_subnets": discovered.get("scanned_subnets") or [],
            },
            "source": "web",
            "status": "success" if failed == 0 else "partial",
        })
        payload: dict[str, object] = {
            "ok": True,
            "auto_register": auto_register,
            "seed": seed_info,
            "peers": peer_entries,
            "discovered": len(peer_entries),
            "scanned_subnets": discovered.get("scanned_subnets") or [],
            "errors": discovered.get("errors") or [],
            "requests": discovered.get("requests") or 0,
            "results": results,
            "added": added,
            "updated": updated,
            "failed": failed,
        }
        if auto_register:
            payload["devices"] = self._device_summaries()
        self._json(200, payload)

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
        aggregate_clients: list[dict] = []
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
            topo_wan = (((enrich_wan_topology(device_id, snap) or {}).get("data") or {}).get("wan") or {})
            wan_gateway = str(topo_wan.get("gateway") or wan.get("gateway") or "").strip()
            upstream = _find_upstream_device(device_id, wan_gateway, devices)
            mesh = data.get("mesh") if isinstance(data.get("mesh"), dict) else {}
            mesh_agents: list[dict] = []
            for agent in mesh.get("agents") or []:
                if not isinstance(agent, dict):
                    continue
                mesh_agents.append({
                    "id": agent.get("id"),
                    "name": agent.get("name"),
                    "model": agent.get("model"),
                    "ip": agent.get("ip"),
                    "status": agent.get("status"),
                    "backhaul": agent.get("backhaul"),
                    "rssi_dbm": agent.get("rssi_dbm"),
                    "clients": agent.get("clients"),
                    "uptime_sec": agent.get("uptime_sec"),
                })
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
                "vendor": dev.get("vendor"),
                "lan_ip": dev.get("lan_ip"),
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
                "wan_gateway": wan_gateway,
                "wan_upstream_id": str((upstream or {}).get("id") or ""),
                "wan_upstream_name": (topo_wan.get("upstream_name") or _device_display_name(upstream)) if upstream else "",
                "wan_king_name": topo_wan.get("king_name") or "",
                "wan_king_ip": topo_wan.get("king_ip") or "",
                "wan_role": topo_wan.get("role_label") or "",
                "wan_role_note": topo_wan.get("role_note") or "",
                "mesh_supported": bool(mesh.get("supported")),
                "mesh_standard": mesh.get("standard") or "",
                "mesh_agents": mesh_agents,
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
                for client in clients:
                    if not isinstance(client, dict):
                        continue
                    if client.get("online", True) is False:
                        continue
                    row = dict(client)
                    row["source_device_id"] = device_id
                    row["source_device_name"] = device.get("name") or device_id
                    aggregate_clients.append(row)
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
            "clients": aggregate_clients,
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
                nas_wifi_plan = None
                nas_wifi_device = None
                wait_info = None
                smart_set_wifi = False
                between_waits: list[dict] = []
                if action == "set_wifi":
                    band_raw = str(params.get("band") or "").strip()
                    smart_flag = (
                        bool(params.get("smart_connect"))
                        or band_raw.lower() in {"both", "all", "dual", "双频合一"}
                        or not band_raw
                    )
                    smart_set_wifi = smart_flag
                    if smart_flag or band_raw == "2.4G":
                        nas_wifi_device = next(
                            (d for d in CONFIG.get("devices", []) if str(d.get("id", "")) == device_id),
                            None,
                        )
                        if nas_wifi_device is not None:
                            nas_wifi_plan = _prepare_nas_wifi_profile([nas_wifi_device], params)

                def between_bands_cb() -> None:
                    w = _wait_for_nas_wifi_reconnect(nas_wifi_plan, nas_wifi_device, timeout=30.0)
                    if w:
                        between_waits.append(w)

                def execute_action():
                    if action == "set_wifi" and smart_set_wifi and hasattr(adapter, "set_wifi_unified"):
                        cb = None
                        if (
                            nas_wifi_plan
                            and nas_wifi_device is not None
                            and device_id in nas_wifi_plan.get("gateway_ids", [])
                        ):
                            cb = between_bands_cb
                        return _call_set_wifi_unified(adapter, params, cb)
                    return adapter.perform(action, params)

                try:
                    result = execute_action()
                except Exception:
                    if (
                        nas_wifi_plan
                        and nas_wifi_device is not None
                        and device_id in nas_wifi_plan.get("gateway_ids", [])
                    ):
                        wait_info = _wait_for_nas_wifi_reconnect(nas_wifi_plan, nas_wifi_device, timeout=20.0)
                        if wait_info and wait_info.get("connected"):
                            result = execute_action()
                            if isinstance(result, dict):
                                result["retried_after_wifi_reconnect"] = True
                        else:
                            raise
                    else:
                        raise
                if between_waits:
                    wait_info = between_waits[-1]
                if (
                    nas_wifi_plan
                    and nas_wifi_device is not None
                    and device_id in nas_wifi_plan.get("gateway_ids", [])
                    and wait_info is None
                ):
                    wait_info = _wait_for_nas_wifi_reconnect(nas_wifi_plan, nas_wifi_device)
                if nas_wifi_plan:
                    nas_summary = {
                        k: nas_wifi_plan.get(k)
                        for k in ("updated", "device", "connection", "ssid", "old_ssid", "verified_ssid", "warnings")
                        if nas_wifi_plan.get(k) not in (None, "", [])
                    }
                    if wait_info:
                        nas_summary["reconnect"] = wait_info
                    if isinstance(result, dict):
                        result["nas_wifi"] = nas_summary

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
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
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
