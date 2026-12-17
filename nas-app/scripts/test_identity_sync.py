"""管理端节点身份自动同步的临时数据目录测试。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
tmp = tempfile.mkdtemp(prefix="opm-identity-test-")
os.environ["RM_DATA_DIR"] = tmp
os.environ["RM_LOG_DIR"] = str(Path(tmp) / "logs")
os.environ["RM_CONFIG_PATH"] = str(Path(tmp) / "config.json")
Path(tmp, "config.json").write_text(json.dumps({
    "devices": [
        {
            "id": "router-192-168-1-193",
            "name": "K2P",
            "adapter": "openwrt",
            "base_url": "http://192.168.1.193:8898",
            "enabled": True,
        },
        {
            "id": "router-192-168-1-166",
            "name": "WE826-Q",
            "adapter": "openwrt",
            "base_url": "http://192.168.1.166:8898",
            "enabled": True,
            "bridge_id": "CE6678279EE6",
            "lan_mac": "CE:66:78:27:9E:E6",
        },
    ],
}), encoding="utf-8")
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT))

from app.config import load_config, update_device_record  # noqa: E402
from app.monitor import Monitor  # noqa: E402
from app.storage import Store  # noqa: E402


class FakeAdapter:
    name = "K2P"

    def collect(self):
        return {
            "online": True,
            "device": {"id": "router-192-168-1-193", "name": "K2P", "mac": "FC:7C:02:10:34:DD",
                       "lan_ip": "192.168.9.1", "model": "Phicomm K2P"},
            "clients": [],
            "wan": {"internet": True},
        }


cfg = load_config()
store = Store()
adapter = FakeAdapter()
monitor = Monitor(cfg, store, {"router-192-168-1-193": adapter})
monitor.poll_now("router-192-168-1-193")
raw = json.loads(Path(tmp, "config.json").read_text(encoding="utf-8"))
dev = next(d for d in raw["devices"] if d["id"] == "router-192-168-1-193")
assert dev["bridge_id"] == "FC7C021034DD", dev
assert dev["lan_mac"] == "FC:7C:02:10:34:DD", dev

# 身份冲突时不能覆盖已有设备。
cfg["devices"].append({
    "id": "router-conflict", "name": "冲突", "adapter": "openwrt",
    "base_url": "http://192.168.1.200:8898", "enabled": True,
})
update_device_record("router-192-168-1-193", {"bridge_id": "OLDID", "lan_mac": "00:11:22:33:44:55"})
dev["bridge_id"] = "OLDID"
dev["lan_mac"] = "00:11:22:33:44:55"
cfg["devices"][-1]["bridge_id"] = "FC7C021034DD"
cfg["devices"][-1]["lan_mac"] = "FC:7C:02:10:34:DD"
cfg["devices"][0]["bridge_id"] = "OLDID"
cfg["devices"][0]["lan_mac"] = "00:11:22:33:44:55"
monitor.poll_now("router-192-168-1-193")
raw2 = json.loads(Path(tmp, "config.json").read_text(encoding="utf-8"))
dev2 = next(d for d in raw2["devices"] if d["id"] == "router-192-168-1-193")
assert dev2["bridge_id"] == "OLDID", dev2
print("IDENTITY_SYNC_TEST_OK")