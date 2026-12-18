from __future__ import annotations

import json
import os
import re
import shlex
import shutil
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

ROOT_DIR = Path(__file__).resolve().parent.parent


def _env_path(name: str, default: Path) -> Path:
    value = os.environ.get(name)
    return Path(value).expanduser() if value else default


# fnOS 等只读安装目录可通过环境变量把可变数据/日志重定向到数据卷。
DATA_DIR = _env_path("RM_DATA_DIR", ROOT_DIR / "data")
LOG_DIR = _env_path("RM_LOG_DIR", ROOT_DIR / "logs")
BACKUP_DIR = DATA_DIR / "backups"
WEB_DIR = ROOT_DIR / "web"
CONFIG_PATH = _env_path("RM_CONFIG_PATH", DATA_DIR / "config.json")
DEVICE_ENV_PATH = DATA_DIR / "device.env"
EXAMPLE_CONFIG_PATH = ROOT_DIR / "config.example.json"
EDITION_FILE = ROOT_DIR / "edition"
PRIVILEGE_FILE = ROOT_DIR.parent / "config" / "privilege"


def installed_edition() -> str:
    """返回安装包运行版本类型：package（专用用户）/ root（兼容版）/ 空（本地源码开发）。"""
    try:
        value = EDITION_FILE.read_text(encoding="utf-8").strip().lower()
        if value in {"package", "root"}:
            return value
    except OSError:
        pass
    try:
        raw = json.loads(PRIVILEGE_FILE.read_text(encoding="utf-8"))
        defaults = raw.get("defaults") if isinstance(raw, dict) else None
        value = str((defaults or {}).get("run-as") or "").strip().lower()
        if value in {"package", "root"}:
            return value
    except (OSError, json.JSONDecodeError, TypeError, AttributeError):
        pass
    return ""

DEFAULT_CONFIG: dict[str, Any] = {
    "host": "127.0.0.1",
    "port": 8891,
    "poll_interval_sec": 5,
    "weak_rssi_dbm": -75,
    "offline_after_missed_polls": 2,
    "update_repo": "TZYLXS/opmanager",
    "report_retention_hours": 48,
    "report_base_url": "",
    "devices": [],
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def password_env_name(device_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9]", "_", device_id).upper()
    return f"RM_PASSWORD_{safe}"


def token_env_name(device_id: str) -> str:
    """路由器插件访问令牌的环境变量名：RM_TOKEN_ + 设备 ID（大写，非字母数字转 _）。"""
    safe = re.sub(r"[^A-Za-z0-9]", "_", device_id).upper()
    return f"RM_TOKEN_{safe}"


def load_config() -> dict[str, Any]:
    """读取 config.json；首次运行从示例复制。令牌/密码优先从环境变量注入。"""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    if not CONFIG_PATH.exists():
        # 兼容早期把 config.json 放在代码根目录的本地运行方式。
        legacy_config = ROOT_DIR / "config.json"
        if legacy_config.exists() and legacy_config.resolve() != CONFIG_PATH.resolve():
            shutil.copyfile(legacy_config, CONFIG_PATH)
        else:
            shutil.copyfile(EXAMPLE_CONFIG_PATH, CONFIG_PATH)

    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raw = {}
    cfg = _deep_merge(DEFAULT_CONFIG, raw)

    if os.environ.get("RM_HOST"):
        cfg["host"] = os.environ["RM_HOST"].strip()
    if os.environ.get("RM_PORT"):
        try:
            cfg["port"] = int(os.environ["RM_PORT"])
        except ValueError:
            pass

    devices = cfg.get("devices", [])
    for device in devices:
        device_id = str(device.get("id", ""))
        # 版本兼容：旧配置里的 8890 端口 / tplink 适配器不再使用。
        env_token = os.environ.get(token_env_name(device_id))
        if not env_token and len(devices) == 1:
            env_token = os.environ.get("RM_TOKEN")
        if env_token:
            device["token"] = env_token
        else:
            device["token"] = str(device.get("token") or "")

        env_password = os.environ.get(password_env_name(device_id))
        if env_password:
            device["password"] = env_password
        else:
            device.setdefault("password", "")
        device.setdefault("timeout_sec", 8)
        device.setdefault("enabled", True)
        device.setdefault("adapter", "openwrt")

    # 首次升级旧配置时，如果端口仍是旧的 8890 且没有显式设置 RM_PORT，自动改用 8891。
    if not os.environ.get("RM_PORT") and cfg.get("port") == 8890:
        cfg["port"] = 8891

    return cfg


def normalize_base_url(value: str, default_port: int = 8898) -> str:
    """把用户填写的网关 IP / 地址规范化为路由器插件 base_url。

    支持 192.168.1.1、192.168.1.1:8898、http://192.168.1.1 等写法；
    未写协议时默认 http，未写端口时默认插件端口 8898。
    """
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("路由器网关 IP 不能为空")
    if any(ch in raw for ch in ("\r", "\n", " ", "\t")):
        raise ValueError("路由器网关 IP 不能包含空白或换行")
    if "://" not in raw:
        raw = "http://" + raw
    parsed = urlsplit(raw)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("仅支持 http / https 协议")
    host = parsed.hostname
    if not host:
        raise ValueError("路由器网关 IP 格式不正确")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ValueError("路由器网关 IP 不应包含路径或查询参数")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("路由器网关端口不正确") from exc
    if port is None:
        port = default_port
    host_part = f"[{host}]" if ":" in host else host
    return f"{parsed.scheme}://{host_part}:{port}"


def gateway_host_from_base_url(base_url: str) -> str:
    """从 base_url 提取用于表单回显的网关主机名/IP。"""
    raw = str(base_url or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "http://" + raw
    try:
        return urlsplit(raw).hostname or ""
    except ValueError:
        return ""


def update_config_settings(updates: dict[str, Any]) -> None:
    """更新 config.json 顶层非敏感设置（如更新源仓库），保留已有设备与其它字段。"""
    if not updates:
        return
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raw = {}
    for key, value in updates.items():
        if key in {"devices", "password", "token"}:
            continue
        raw[key] = value
    payload = json.dumps(raw, ensure_ascii=False, indent=2) + "\n"
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, CONFIG_PATH)


def update_device_record(device_id: str, updates: dict[str, Any]) -> None:
    """只更新 config.json 中指定设备的指定字段，避免把密钥写入 config.json。"""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raw = {}
    changed = False
    for device in raw.get("devices", []) or []:
        if str(device.get("id", "")) == device_id:
            for key, value in updates.items():
                if key in {"password", "token"}:
                    continue
                device[key] = value
            changed = True
            break
    if not changed:
        raise ValueError("设备不存在于 config.json")
    payload = json.dumps(raw, ensure_ascii=False, indent=2) + "\n"
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, CONFIG_PATH)


def delete_device_record(device_id: str) -> None:
    """从 config.json 删除指定设备记录（不包含密钥）。"""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raw = {}
    devices = raw.get("devices", []) or []
    kept = [d for d in devices if str(d.get("id", "")) != device_id]
    if len(kept) == len(devices):
        raise ValueError("设备不存在于 config.json")
    raw["devices"] = kept
    payload = json.dumps(raw, ensure_ascii=False, indent=2) + "\n"
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, CONFIG_PATH)


def remove_device_env(keys: list[str]) -> None:
    """从 device.env 删除指定变量行，保持 600 权限。"""
    if not keys:
        return
    try:
        existing = DEVICE_ENV_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        return
    key_set = set(keys)
    out: list[str] = []
    for line in existing.splitlines():
        stripped = line.strip()
        matched = False
        for key in key_set:
            if re.match(rf"^(?:export\s+)?{re.escape(key)}=", stripped):
                matched = True
                break
        if not matched:
            out.append(line)
    content = "\n".join(out) + ("\n" if out else "")
    tmp = DEVICE_ENV_PATH.with_suffix(".env.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, DEVICE_ENV_PATH)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    try:
        os.chmod(DEVICE_ENV_PATH, 0o600)
    except OSError:
        pass


def upsert_device_records(records: list[dict[str, Any]]) -> None:
    """批量写入/更新 config.json 中的设备记录（不包含密码与令牌）。"""
    if not records:
        return
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raw = {}
    devices = raw.setdefault("devices", [])
    if not isinstance(devices, list):
        devices = []
        raw["devices"] = devices
    for record in records:
        record_id = str(record.get("id", ""))
        if not record_id:
            continue
        clean = {k: v for k, v in record.items() if k not in {"password", "token"}}
        existing = next((d for d in devices if str(d.get("id", "")) == record_id), None)
        if existing is None:
            devices.append(clean)
        else:
            existing.update(clean)
    payload = json.dumps(raw, ensure_ascii=False, indent=2) + "\n"
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, CONFIG_PATH)


def update_device_env(updates: dict[str, str]) -> None:
    """原子更新 device.env 中指定变量，保留其它行与注释，并保持 600 权限。"""
    if not updates:
        return
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        existing = DEVICE_ENV_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        existing = ""
    lines = existing.splitlines()
    pending = dict(updates)
    out: list[str] = []
    for line in lines:
        matched_key = None
        stripped = line.strip()
        for key in updates:
            pattern = rf"^(?:export\s+)?{re.escape(key)}="
            if re.match(pattern, stripped):
                matched_key = key
                break
        if matched_key is not None:
            prefix = "export " if stripped.startswith("export ") else ""
            if matched_key in pending:
                out.append(f"{prefix}{matched_key}={shlex.quote(pending.pop(matched_key))}")
            continue
        out.append(line)
    for key, value in pending.items():
        out.append(f"{key}={shlex.quote(value)}")
    content = "\n".join(out) + "\n"
    tmp = DEVICE_ENV_PATH.with_suffix(".env.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.chmod(tmp, 0o600)
        os.replace(tmp, DEVICE_ENV_PATH)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def public_device_config(device: dict[str, Any]) -> dict[str, Any]:
    """返回可给前端的设备配置，去除令牌/密码等敏感字段。"""
    device_id = str(device.get("id", ""))
    return {
        "id": device_id,
        "name": device.get("name"),
        "adapter": device.get("adapter"),
        "base_url": device.get("base_url"),
        "gateway_ip": gateway_host_from_base_url(str(device.get("base_url") or "")),
        "username": device.get("username", ""),
        "enabled": device.get("enabled", True),
        "note": device.get("note", ""),
        "has_password": bool(device.get("password")),
        "password_env": password_env_name(device_id),
        "has_token": bool(device.get("token")),
        "token_env": token_env_name(device_id),
    }