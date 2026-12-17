from __future__ import annotations

import ipaddress
import json
import socket
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

AGENT_PORT = 8898
SCAN_WORKERS = 48
TCP_TIMEOUT = 0.25
HTTP_TIMEOUT = 1.5


def normalize_mac(value: object) -> str:
    raw = str(value or "").strip().upper().replace("-", ":")
    compact = raw.replace(":", "")
    if len(compact) != 12 or any(ch not in "0123456789ABCDEF" for ch in compact):
        return ""
    return compact


def _scan_subnets(base_urls: list[str]) -> list[ipaddress.IPv4Network]:
    nets: list[ipaddress.IPv4Network] = []
    seen: set[str] = set()
    for raw in base_urls:
        text = str(raw or "").strip()
        if not text:
            continue
        if "://" not in text:
            text = "http://" + text
        try:
            host = urlsplit(text).hostname or ""
            ip = ipaddress.ip_address(host)
        except (ValueError, TypeError):
            continue
        if not isinstance(ip, ipaddress.IPv4Address):
            continue
        if not ip.is_private:
            continue
        net = ipaddress.ip_network(f"{ip}/24", strict=False)
        key = str(net)
        if key not in seen:
            seen.add(key)
            nets.append(net)
    return nets


def _tcp_open(host: str) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(TCP_TIMEOUT)
    try:
        return sock.connect_ex((host, AGENT_PORT)) == 0
    except OSError:
        return False
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _http_json(host: str, path: str, token: str | None = None) -> dict | None:
    url = f"http://{host}:{AGENT_PORT}{path}"
    headers = {"Accept": "application/json"}
    if token:
        headers["X-Agent-Token"] = token
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            body = resp.read()
        obj = json.loads(body.decode("utf-8"))
        return obj if isinstance(obj, dict) else None
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, socket.timeout,
            OSError, ValueError, json.JSONDecodeError, UnicodeDecodeError):
        return None


def discover_moved_device(base_urls: list[str], token: str, identity: str) -> str | None:
    """在同一 /24 网段内查找身份匹配的 openwrt-manager-agent 新 IP。"""
    token = str(token or "").strip()
    target = normalize_mac(identity)
    if not token or not target:
        return None
    nets = _scan_subnets(base_urls)
    if not nets:
        return None
    hosts: list[str] = []
    for net in nets:
        hosts.extend(str(ip) for ip in net.hosts())
    if not hosts:
        return None
    with ThreadPoolExecutor(max_workers=SCAN_WORKERS) as pool:
        open_map = list(pool.map(_tcp_open, hosts))
    candidates = [host for host, is_open in zip(hosts, open_map) if is_open]
    for host in candidates:
        health = _http_json(host, "/api/v1/health")
        if not health or health.get("service") != "openwrt-manager-agent":
            continue
        if health.get("token_configured") is False:
            continue
        status = _http_json(host, "/api/v1/status", token)
        if not status:
            continue
        device = status.get("device") if isinstance(status.get("device"), dict) else {}
        macs = {normalize_mac(device.get("mac")), normalize_mac(device.get("lan_mac"))}
        if target in macs:
            return host
        bridge = _http_json(host, "/api/v1/bridge/identity", token)
        if bridge:
            ident = bridge.get("identity") if isinstance(bridge.get("identity"), dict) else {}
            macs = {
                normalize_mac(ident.get("lan_mac")),
                normalize_mac(ident.get("id")),
            }
            if target in macs:
                return host
    return None