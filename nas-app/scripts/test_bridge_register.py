"""Bridge 自动注册逻辑的临时数据目录测试。"""
from __future__ import annotations

import os
import sys
import tempfile
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
tmp = tempfile.mkdtemp(prefix="opm-bridge-test-")
os.environ["RM_DATA_DIR"] = tmp
os.environ["RM_LOG_DIR"] = str(Path(tmp) / "logs")
os.environ["RM_CONFIG_PATH"] = str(Path(tmp) / "config.json")
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

from app import main as opmain  # noqa: E402

TOKEN = "shared-token-123"
before_count = len(opmain.CONFIG.get("devices", []))
peers = [{
    "name": "wrt-b", "base_url": "http://192.168.1.2:8898",
    "lan_ip": "192.168.1.2", "lan_mac": "AA:BB:CC:DD:EE:02",
    "model": "QWRT MT7621", "soc": "MT7621", "arch": "mipsel_24kc",
    "agent_version": "1.3.0",
}]
results, added, updated, failed = opmain.Handler._bridge_register_peers(None, TOKEN, peers)
assert added == 1 and updated == 0 and failed == 0, (results, added, updated, failed)
new_id = results[0]["id"]
assert new_id == "router-192-168-1-2", new_id

cfg = json.loads(Path(tmp, "config.json").read_text(encoding="utf-8"))
dev = next(d for d in cfg["devices"] if d["id"] == new_id)
assert dev["base_url"] == "http://192.168.1.2:8898"
assert dev["enabled"] is True
assert "token" not in dev and "password" not in dev
env_text = Path(tmp, "device.env").read_text(encoding="utf-8")
assert "RM_TOKEN_ROUTER_192_168_1_2=shared-token-123" in env_text, env_text
assert new_id in opmain.ADAPTERS

# 再次注册同一 URL 应走更新分支并保持同 ID，不新增重复设备。
results2, added2, updated2, failed2 = opmain.Handler._bridge_register_peers(None, TOKEN, peers)
assert added2 == 0 and updated2 == 1 and failed2 == 0, (results2, added2, updated2, failed2)
assert results2[0]["id"] == new_id
cfg2 = json.loads(Path(tmp, "config.json").read_text(encoding="utf-8"))
assert len(cfg2["devices"]) == before_count + 1, cfg2["devices"]
assert sum(1 for d in cfg2["devices"] if d["id"] == new_id) == 1
assert next(d for d in cfg2["devices"] if d["id"] == new_id)["bridge_id"] == "AABBCCDDEE02"

# 同一节点身份换 IP 后，应继续更新原设备并刷新 base_url，而不是新增重复设备。
moved = [dict(peers[0], base_url="http://192.168.9.20:8898", lan_ip="192.168.9.20")]
results3, added3, updated3, failed3 = opmain.Handler._bridge_register_peers(None, TOKEN, moved)
assert added3 == 0 and updated3 == 1 and failed3 == 0, (results3, added3, updated3, failed3)
assert results3[0]["id"] == new_id, results3
assert results3[0]["matched_by"] == "identity", results3
assert results3[0]["ip_changed"] is True, results3
cfg3 = json.loads(Path(tmp, "config.json").read_text(encoding="utf-8"))
assert len(cfg3["devices"]) == before_count + 1, cfg3["devices"]
dev3 = next(d for d in cfg3["devices"] if d["id"] == new_id)
assert dev3["base_url"] == "http://192.168.9.20:8898", dev3
print("BRIDGE_REGISTER_TEST_OK", new_id)