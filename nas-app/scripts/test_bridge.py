"""Bridge 菊花链发现逻辑的本地模拟测试（不依赖路由器）。"""
from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
import bridge  # noqa: E402

TOKEN = "shared-test-token"


def make_node(name: str, ip: str, cidr: str, base_url: str) -> dict:
    return {
        "id": name.upper(), "name": name, "hostname": name,
        "model": "QWRT", "soc": "MT7621", "arch": "mipsel_24kc",
        "firmware": "OpenWrt", "lan_ip": ip, "lan_mac": "AA:BB:CC:DD:EE:01",
        "lan_cidr": cidr, "base_url": base_url, "agent_version": "1.3.0",
    }


class MockState:
    def __init__(self, name: str, ip: str, cidr: str):
        self.name = name
        self.ip = ip
        self.cidr = cidr
        self.peers: list[dict] = []
        self.server: ThreadingHTTPServer | None = None

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}"


def start_mock(state: MockState) -> None:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_GET(self):
            if self.path != "/api/v1/bridge/peers":
                self.send_response(404)
                self.end_headers()
                return
            if self.headers.get("X-Agent-Token") != TOKEN:
                body = json.dumps({"ok": False, "code": "unauthorized"}).encode()
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            me = make_node(state.name, state.ip, state.cidr, state.base_url)
            payload = {
                "ok": True, "service": "openwrt-manager-agent", "version": "1.3.0",
                "self": me, "peers": state.peers, "scan": {},
            }
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    state.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=state.server.serve_forever, daemon=True).start()


def main() -> int:
    a = MockState("wrt-a", "192.168.1.1", "192.168.1.0/24")
    b = MockState("wrt-b", "192.168.2.1", "192.168.2.0/24")
    c = MockState("wrt-c", "192.168.3.1", "192.168.3.0/24")
    for s in (a, b, c):
        start_mock(s)
    a.peers = [make_node("wrt-b", b.ip, b.cidr, b.base_url)]
    b.peers = [make_node("wrt-c", c.ip, c.cidr, c.base_url)]
    try:
        result = bridge.discover_bridge(a.base_url, TOKEN)
        assert len(result["peers"]) == 2, result
        names = sorted(p["name"] for p in result["peers"])
        assert names == ["wrt-b", "wrt-c"], names
        assert result["requests"] == 3, result["requests"]
        assert result["scanned_subnets"] == [
            "192.168.1.0/24", "192.168.2.0/24", "192.168.3.0/24",
        ], result["scanned_subnets"]

        # 同网段设备已由种子节点扫描，不再重复请求。
        b.cidr = "192.168.1.0/24"
        a.peers = [make_node("wrt-b", b.ip, b.cidr, b.base_url)]
        result_same = bridge.discover_bridge(a.base_url, TOKEN)
        assert len(result_same["peers"]) == 1, result_same
        assert result_same["requests"] == 1, result_same["requests"]

        try:
            bridge.discover_bridge(a.base_url, "wrong-token")
            raise AssertionError("wrong token should fail")
        except bridge.BridgeError as exc:
            assert exc.code == "bridge_unauthorized", exc.code
    finally:
        for s in (a, b, c):
            if s.server:
                s.server.shutdown()
                s.server.server_close()
    print("BRIDGE_SELF_TEST_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())