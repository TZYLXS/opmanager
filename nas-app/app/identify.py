"""终端设备识别：主机名规则优先，MAC OUI 厂商库作为兜底。"""
from __future__ import annotations

from typing import Any

from .oui import identify_mac

# 主机名前缀规则（不区分大小写）。后续可继续补充其他设备类型。
HOSTNAME_RULES: tuple[tuple[str, str, str], ...] = (
    ("trim", "飞牛（fnOS）", "NAS"),
)


def identify_client(client: dict[str, Any]) -> dict[str, Any]:
    mac_info = identify_mac(str(client.get("mac") or ""))
    name = str(client.get("name") or "").strip()
    lowered = name.lower()
    recognized_name = ""
    device_type = ""
    identification_source = "ieee-oui" if mac_info.get("vendor") else ""
    for prefix, label, kind in HOSTNAME_RULES:
        if lowered.startswith(prefix):
            recognized_name = label
            device_type = kind
            identification_source = "hostname-rule"
            break
    return {
        **mac_info,
        "recognized_name": recognized_name,
        "device_type": device_type,
        "identification_source": identification_source,
    }