"""内置 IEEE 官方 OUI 厂商查询（离线，无第三方依赖）。

数据由 scripts/update_oui.py 从 IEEE Registration Authority 公共注册表生成，
保存在 app/assets/ieee_oui.tsv.gz，随应用包一起发布。
"""
from __future__ import annotations

import gzip
import re
import threading
from pathlib import Path

DATA_PATH = Path(__file__).resolve().parent / "assets" / "ieee_oui.tsv.gz"

_lock = threading.Lock()
_loaded = False
_oui_table: dict[str, str] = {}
_meta: dict[str, str] = {}


def _ensure_loaded() -> None:
    global _loaded
    if _loaded:
        return
    with _lock:
        if _loaded:
            return
        table: dict[str, str] = {}
        meta: dict[str, str] = {}
        try:
            with gzip.open(DATA_PATH, "rt", encoding="utf-8") as fh:
                for line in fh:
                    line = line.rstrip("\n")
                    if not line:
                        continue
                    if line.startswith("#"):
                        body = line[1:].strip()
                        if "=" in body:
                            key, value = body.split("=", 1)
                            meta[key.strip()] = value.strip()
                        continue
                    if line.startswith("prefix\t"):
                        continue
                    prefix, sep, org = line.partition("\t")
                    if sep and prefix and org:
                        table[prefix.upper()] = org
        except FileNotFoundError:
            table = {}
        _oui_table.update(table)
        _meta.update(meta)
        _loaded = True


def normalize_mac(mac: str) -> str:
    return re.sub(r"[^0-9A-Fa-f]", "", str(mac or "")).upper()


def is_randomized_mac(mac: str) -> bool:
    """判断是否为本地管理地址（随机/私有 MAC）。

    IEEE 规定首字节 bit 1 为本地管理位；置 1 时不代表厂商 OUI。
    """
    raw = normalize_mac(mac)
    if len(raw) != 12:
        return False
    return bool(int(raw[:2], 16) & 0x02)


def lookup_vendor(mac: str) -> str:
    """按最长前缀查询厂商；随机 MAC 或未命中返回空字符串。"""
    raw = normalize_mac(mac)
    if len(raw) != 12 or is_randomized_mac(raw):
        return ""
    _ensure_loaded()
    for length in (9, 7, 6):
        vendor = _oui_table.get(raw[:length])
        if vendor:
            return vendor
    return ""


def identify_mac(mac: str) -> dict[str, object]:
    raw = normalize_mac(mac)
    randomized = is_randomized_mac(raw)
    vendor = lookup_vendor(raw)
    if randomized:
        display = "随机 MAC（本地管理地址）"
    elif vendor:
        display = vendor
    elif len(raw) == 12:
        display = "未知厂商"
    else:
        display = ""
    return {
        "mac": raw,
        "mac_randomized": randomized,
        "vendor": vendor,
        "vendor_display": display,
        "vendor_source": "ieee-oui" if vendor else "",
    }


def metadata() -> dict[str, object]:
    _ensure_loaded()
    return {
        "builtin": DATA_PATH.exists(),
        "entries": len(_oui_table),
        "generated": _meta.get("generated", ""),
        "sources": [s for s in _meta.get("sources", "").split(";") if s],
    }