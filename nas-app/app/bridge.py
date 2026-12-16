from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from collections import deque
from typing import Any
from urllib.parse import urlsplit

BRIDGE_SERVICE = "openwrt-manager-agent"


class BridgeError(Exception):
    """NAS 端 Bridge 菊花链发现过程中的可展示错误。"""

    def __init__(self, message: str, code: str = "bridge_error"):
        super().__init__(message)
        self.code = code


def _clean_base_url(value: object, default_port: int = 8898) -> str:
    raw = str(value or "").strip().rstrip("/")
    if not raw:
        return ""
    if "://" not in raw:
        raw = "http://" + raw
    try:
        parsed = urlsplit(raw)
        if parsed.scheme not in {"http", "https"}:
            return ""
        host = parsed.hostname
        if not host:
            return ""
        port = parsed.port or default_port
    except ValueError:
        return ""
    host_part = f"[{host}]" if ":" in host else host
    return f"{parsed.scheme}://{host_part}:{port}"


def normalize_bridge_node(raw: object, fallback_base_url: str = "") -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    base_url = _clean_base_url(raw.get("base_url") or fallback_base_url)
    lan_ip = str(raw.get("lan_ip") or "").strip()
    if not base_url and lan_ip:
        base_url = _clean_base_url(lan_ip)
    if not base_url:
        return None
    node = {
        "id": str(raw.get("id") or "").strip(),
        "name": str(raw.get("name") or raw.get("hostname") or lan_ip or "OpenWrt").strip(),
        "hostname": str(raw.get("hostname") or "").strip(),
        "model": str(raw.get("model") or "").strip(),
        "soc": str(raw.get("soc") or "").strip(),
        "arch": str(raw.get("arch") or "").strip(),
        "firmware": str(raw.get("firmware") or "").strip(),
        "lan_ip": lan_ip,
        "lan_mac": str(raw.get("lan_mac") or "").strip().upper(),
        "lan_cidr": str(raw.get("lan_cidr") or "").strip(),
        "base_url": base_url,
        "agent_version": str(raw.get("agent_version") or "").strip(),
    }
    if not node["id"]:
        node["id"] = node["lan_mac"].replace(":", "") or lan_ip or base_url
    return node


def _node_key(node: dict[str, Any]) -> str:
    return str(node.get("id") or "").strip() or str(node.get("lan_mac") or "").strip() or str(node.get("base_url") or "")


def fetch_bridge_peers(base_url: str, token: str, timeout: float = 18.0) -> dict[str, Any]:
    base = _clean_base_url(base_url)
    if not base:
        raise BridgeError("路由器插件地址无效", code="bridge_invalid_url")
    if not str(token or "").strip():
        raise BridgeError("缺少 API Token，无法访问路由器 Bridge 接口", code="bridge_no_token")
    url = base + "/api/v1/bridge/peers"
    req = urllib.request.Request(url, method="GET", headers={
        "Accept": "application/json",
        "User-Agent": "opmanager-nas/1.5",
        "X-Agent-Token": str(token),
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
    except urllib.error.HTTPError as exc:
        detail = ""
        code = "bridge_http_error"
        try:
            obj = json.loads(exc.read().decode("utf-8", "replace"))
            if isinstance(obj, dict):
                detail = str(obj.get("error") or "")
                code = str(obj.get("code") or "")
        except (ValueError, UnicodeDecodeError):
            detail = ""
        if exc.code in (401, 403):
            raise BridgeError(
                f"路由器 {base} Bridge 鉴权失败（HTTP {exc.code}）：该设备的 token 与局域网共享 token 不一致",
                code="bridge_unauthorized",
            ) from exc
        if exc.code == 404:
            raise BridgeError(
                f"路由器 {base} 的插件不支持 Bridge 接口（HTTP 404），请先将插件升级到 1.3.0 或更高版本",
                code="bridge_unsupported",
            ) from exc
        if exc.code == 503 and code == "token_not_configured":
            raise BridgeError(f"路由器 {base} 的插件尚未配置 token", code="token_not_configured") from exc
        raise BridgeError(
            f"路由器 {base} Bridge 接口返回 HTTP {exc.code}：{detail or code or '未知错误'}",
            code=code or "bridge_http_error",
        ) from exc
    except urllib.error.URLError as exc:
        raise BridgeError(f"无法连接路由器插件 {base}：{exc.reason}", code="bridge_unreachable") from exc
    except (TimeoutError, socket.timeout, OSError) as exc:
        raise BridgeError(f"路由器 {base} Bridge 接口请求超时或连接失败：{exc}", code="bridge_timeout") from exc
    try:
        payload = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise BridgeError(f"路由器 {base} Bridge 接口返回非法 JSON", code="bridge_bad_response") from exc
    if not isinstance(payload, dict) or not payload.get("ok"):
        raise BridgeError(f"路由器 {base} Bridge 接口返回失败", code="bridge_bad_response")
    if str(payload.get("service") or "") != BRIDGE_SERVICE:
        raise BridgeError(f"路由器 {base} 不是 openwrt-manager-agent 插件", code="bridge_bad_response")
    return payload


def discover_bridge(seed_base_url: str, token: str, max_depth: int = 3,
                    max_nodes: int = 32, request_timeout: float = 18.0) -> dict[str, Any]:
    """从种子路由器开始按菊花链广度优先发现同一局域网/级联网段内同 token 的插件节点。"""
    seed_base = _clean_base_url(seed_base_url)
    if not seed_base:
        raise BridgeError("种子路由器地址无效", code="bridge_invalid_url")
    max_depth = max(0, min(int(max_depth), 4))
    max_nodes = max(1, min(int(max_nodes), 64))

    try:
        seed_payload = fetch_bridge_peers(seed_base, token, timeout=request_timeout)
    except BridgeError:
        raise
    seed = normalize_bridge_node(seed_payload.get("self"), seed_base)
    if seed is None:
        seed = normalize_bridge_node({"name": "OpenWrt", "lan_ip": "", "base_url": seed_base}, seed_base)
    assert seed is not None

    seen_keys: set[str] = {_node_key(seed), seed_base}
    scanned_urls: set[str] = set()
    scanned_subnets: set[str] = set()
    peers_by_key: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    requests_made = 1

    seed_cidr = str(seed.get("lan_cidr") or "").strip()
    if seed_cidr:
        scanned_subnets.add(seed_cidr)
    queue: deque[tuple[str, dict[str, Any], int, dict[str, Any] | None]] = deque()
    queue.append((seed_base, seed, 0, seed_payload))

    while queue:
        base_url, node, depth, cached_payload = queue.popleft()
        if base_url in scanned_urls:
            continue
        scanned_urls.add(base_url)
        cidr = str(node.get("lan_cidr") or "").strip()
        if depth > 0 and cidr and cidr in scanned_subnets:
            # 同一二层网段已由前一台路由器扫描过，无需重复扫描。
            continue
        payload = cached_payload
        if payload is None:
            try:
                payload = fetch_bridge_peers(base_url, token, timeout=request_timeout)
                requests_made += 1
            except BridgeError as exc:
                errors.append(f"{node.get('name') or base_url}（{base_url}）：{exc}")
                continue
        self_node = normalize_bridge_node(payload.get("self"), base_url) or node
        self_cidr = str(self_node.get("lan_cidr") or "").strip()
        if self_cidr:
            scanned_subnets.add(self_cidr)
        raw_peers = payload.get("peers")
        if not isinstance(raw_peers, list):
            raw_peers = []
        for raw_peer in raw_peers:
            peer = normalize_bridge_node(raw_peer)
            if peer is None:
                continue
            key = _node_key(peer)
            if key in seen_keys or peer["base_url"] in seen_keys or peer["base_url"] == seed_base:
                continue
            seen_keys.add(key)
            seen_keys.add(peer["base_url"])
            peers_by_key[key] = peer
            if len(peers_by_key) >= max_nodes:
                continue
            if depth < max_depth and peer["base_url"] not in scanned_urls:
                peer_cidr = str(peer.get("lan_cidr") or "").strip()
                if peer_cidr and peer_cidr in scanned_subnets:
                    continue
                queue.append((peer["base_url"], peer, depth + 1, None))

    peers = list(peers_by_key.values())
    peers.sort(key=lambda p: (str(p.get("lan_ip") or ""), str(p.get("base_url") or "")))
    return {
        "ok": True,
        "seed": seed,
        "peers": peers,
        "scanned_subnets": sorted(scanned_subnets),
        "requests": requests_made,
        "errors": errors,
    }