from __future__ import annotations

from typing import Any

from .base import (
    AdapterError,
    AuthError,
    ProtocolPendingError,
    RouterAdapter,
    UnsupportedAction,
)
from .mock import MockTPAdapter
from .openwrt import OpenWrtAdapter


def create_adapter(device_config: dict[str, Any]) -> RouterAdapter:
    kind = str(device_config.get("adapter", "openwrt")).lower()
    if kind in {"openwrt", "qwrt", "openwrt-agent", "qwrt-agent", "openwrt_manager"}:
        return OpenWrtAdapter(device_config)
    if kind in {"mock", "simulate", "demo"}:
        return MockTPAdapter(device_config)
    raise AdapterError(f"未知适配器类型: {kind}")


__all__ = [
    "AdapterError",
    "AuthError",
    "ProtocolPendingError",
    "RouterAdapter",
    "UnsupportedAction",
    "create_adapter",
    "MockTPAdapter",
    "OpenWrtAdapter",
]