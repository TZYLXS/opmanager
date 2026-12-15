from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from typing import Any

from ..storage import now_iso
from .base import RouterAdapter


class MockTPAdapter(RouterAdapter):
    """离线仿真适配器。

    用于在没有设备密码、尚未完成真实 CGI 逆向时开发和演示面板。
    所有状态均为虚构，写操作只改变进程内状态并生成仿真备份，不会访问真实路由器。
    """

    adapter_type = "mock"
    vendor = "TP-LINK (simulated)"

    def __init__(self, config: dict[str, Any]):
        super().__init__(config)
        self._boot_time = time.time() - 3 * 86400 - 4 * 3600
        self._wifi = [
            {
                "band": "2.4G",
                "ssid": "Demo-WiFi-2.4G",
                "enabled": True,
                "channel": "6",
                "width": "40MHz",
                "security": "WPA2-PSK",
                "clients": 5,
            },
            {
                "band": "5G",
                "ssid": "Demo-WiFi-5G",
                "enabled": True,
                "channel": "44",
                "width": "160MHz",
                "security": "WPA2-PSK",
                "clients": 8,
            },
        ]
        self._clients = [
            {
                "name": "DEMO-LAPTOP (WLAN)",
                "mac": "AA-BB-CC-00-00-01",
                "ip": "192.168.10.109",
                "connection": "5G Wi-Fi",
                "rssi_dbm": -86,
                "tx_rate_mbps": 144,
                "rx_rate_mbps": 34,
                "online": True,
                "wired": False,
            },
            {
                "name": "NAS-LAN",
                "mac": "AA-BB-CC-00-00-02",
                "ip": "192.168.10.70",
                "connection": "有线",
                "rssi_dbm": None,
                "tx_rate_mbps": 1000,
                "rx_rate_mbps": 1000,
                "online": True,
                "wired": True,
            },
            {
                "name": "DEMO-UPLINK",
                "mac": "AA-BB-CC-00-00-03",
                "ip": "192.168.10.10",
                "connection": "有线",
                "rssi_dbm": None,
                "tx_rate_mbps": 1000,
                "rx_rate_mbps": 1000,
                "online": True,
                "wired": True,
            },
            {
                "name": "Phone-Demo",
                "mac": "AA-BB-CC-00-00-04",
                "ip": "192.168.10.121",
                "connection": "5G Wi-Fi",
                "rssi_dbm": -52,
                "tx_rate_mbps": 1201,
                "rx_rate_mbps": 980,
                "online": True,
                "wired": False,
            },
        ]

    def probe(self) -> dict[str, Any]:
        return {
            "reachable": True,
            "simulated": True,
            "base_url": self.base_url,
            "title": "WTA301 (mock)",
            "adapter": self.adapter_type,
        }

    def _uptime(self) -> int:
        return int(time.time() - self._boot_time)

    def collect(self) -> dict[str, Any]:
        bias = sum(ord(ch) for ch in self.device_id) % 17
        mem_total = 268435456
        mem_used = 96 * 1024 * 1024 + bias * 1024 * 1024
        mem_available = mem_total - mem_used
        conn_count = 120 + bias * 7
        return {
            "online": True,
            "simulated": True,
            "collected_at": now_iso(),
            "system": {
                "cpu_usage_pct": round(8.0 + bias * 1.7, 1),
                "cpu_per_core_pct": [round(6.0 + bias * 1.5, 1), round(10.0 + bias * 1.9, 1)],
                "load": [0.12, 0.18, 0.15],
                "memory": {
                    "total": mem_total,
                    "used": mem_used,
                    "available": mem_available,
                    "usage_pct": round(mem_used / mem_total * 100, 1),
                    "swap_total": 0,
                    "swap_free": 0,
                },
                "conntrack": {"count": conn_count, "max": 32768, "usage_pct": round(conn_count / 32768 * 100, 1)},
            },
            "hnat": {
                "supported": True,
                "enabled": True,
                "ppe_count": 2,
                "ppe": [
                    {"id": 0, "usage_pct": round(12.0 + bias * 1.4, 1), "bound": 24 + bias, "total": 2048},
                    {"id": 1, "usage_pct": round(6.0 + bias * 0.9, 1), "bound": 12 + bias, "total": 2048},
                ],
            },
            "device": {
                "id": self.device_id,
                "name": self.name,
                "vendor": "TP-LINK / 运营商定制（仿真）",
                "model": "WTA301",
                "hardware": "AX3000 双频 Wi-Fi 6（仿真）",
                "firmware": "CTC-custom-mock-0.1",
                "mac": "AA-BB-CC-00-00-AA",
                "mode": "路由模式 / e-Link 可自动切桥",
                "mesh_role": "Controller（主设备）",
                "uptime_sec": self._uptime(),
            },
            "wan": {
                "internet": True,
                "status": "connected",
                "ip": "198.51.100.2",
                "gateway": "198.51.100.1",
                "dns": ["203.0.113.53", "198.51.100.53"],
                "uptime_sec": self._uptime(),
                "note": "仿真 WAN 信息；实际以上级光猫/网关为准",
            },
            "wifi": self._wifi,
            "clients": self._clients,
            "mesh": {
                "supported": True,
                "standard": "e-Link / 易展；EasyMesh 以实际固件菜单为准",
                "controller": {
                    "id": "demo-router-main",
                    "name": "客厅主路由（仿真）",
                    "model": "WTA301",
                    "ip": "192.168.10.1",
                    "status": "online",
                    "backhaul": "本地",
                    "rssi_dbm": None,
                    "clients": 13,
                    "uptime_sec": self._uptime(),
                },
                "agents": [
                    {
                        "id": "wta301-agent-demo",
                        "name": "卧室从路由（仿真）",
                        "model": "WTA301",
                        "ip": "192.168.10.2",
                        "status": "online",
                        "backhaul": "5G 无线回传",
                        "rssi_dbm": -58,
                        "clients": 3,
                        "uptime_sec": self._uptime() - 3600,
                    }
                ],
            },
        }

    def reboot(self) -> dict[str, Any]:
        self._boot_time = time.time()
        return {"accepted": True, "simulated": True, "message": "仿真重启指令已接受，未访问真实设备"}

    def set_wifi(self, params: dict[str, Any]) -> dict[str, Any]:
        band = str(params.get("band", "5G"))
        for radio in self._wifi:
            if radio["band"] == band:
                if params.get("ssid"):
                    radio["ssid"] = str(params["ssid"])
                if params.get("enabled") is not None:
                    radio["enabled"] = bool(params["enabled"])
                if params.get("channel"):
                    radio["channel"] = str(params["channel"])
                return {"accepted": True, "simulated": True, "wifi": radio}
        raise ValueError(f"未找到频段: {band}")

    def mesh_pair(self, params: dict[str, Any]) -> dict[str, Any]:
        return {
            "accepted": True,
            "simulated": True,
            "pair_window_sec": 120,
            "message": "仿真配对：请在 2 分钟内按下主/从设备易展或 WPS 键",
            "params": params,
        }

    def backup_config(self) -> tuple[str, bytes, str]:
        payload = {
            "simulated": True,
            "device_id": self.device_id,
            "model": "WTA301",
            "exported_at": now_iso(),
            "wifi": self._wifi,
            "clients": self._clients,
            "note": "这是管理器缓存的仿真状态备份，不是路由器原厂配置文件。",
        }
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        filename = f"{self.device_id}-mock-state-{stamp}.json"
        return filename, json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"), "application/json"
