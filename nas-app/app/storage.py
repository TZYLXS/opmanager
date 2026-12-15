from __future__ import annotations

import json
import threading
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import BACKUP_DIR, DATA_DIR

VALID_KINDS = {"snapshots", "events", "audit", "actions"}


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def redact(params: dict[str, Any] | None) -> dict[str, Any]:
    if not params:
        return {}
    blocked = {"password", "passwd", "key", "secret", "token", "psk", "wifi_password"}
    out: dict[str, Any] = {}
    for key, value in params.items():
        if any(word in key.lower() for word in blocked):
            out[key] = "***REDACTED***"
        elif isinstance(value, dict):
            out[key] = redact(value)
        else:
            out[key] = value
    return out


class Store:
    """JSON/JSONL 文件存储。

    路由器管理器只保存少量快照、事件和审计记录，因此不引入数据库；
    后续若需要长期指标查询，可再替换为 MySQL/时序库，接口保持不变。
    """

    def __init__(self, data_dir: Path = DATA_DIR):
        self.data_dir = data_dir
        self.backup_dir = BACKUP_DIR
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._memory_events: deque[dict[str, Any]] = deque(maxlen=500)
        self._load_recent_events()

    def _path(self, kind: str) -> Path:
        if kind not in VALID_KINDS:
            raise ValueError(f"invalid storage kind: {kind}")
        return self.data_dir / f"{kind}.jsonl"

    def append(self, kind: str, record: dict[str, Any]) -> dict[str, Any]:
        if kind not in VALID_KINDS:
            raise ValueError(f"invalid storage kind: {kind}")
        record = dict(record)
        record.setdefault("ts", now_iso())
        line = json.dumps(record, ensure_ascii=False, sort_keys=True)
        with self._lock:
            with self._path(kind).open("a", encoding="utf-8") as f:
                f.write(line + "\n")
            if kind == "events":
                self._memory_events.append(record)
        return record

    def tail(self, kind: str, limit: int = 100) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 2000))
        path = self._path(kind)
        if not path.exists():
            return []
        with self._lock:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        items: list[dict[str, Any]] = []
        for line in lines[-limit:]:
            line = line.strip()
            if not line:
                continue
            try:
                items.append(json.loads(line))
            except json.JSONDecodeError:
                items.append({"raw": line})
        return items

    def save_state(self, name: str, state: dict[str, Any]) -> None:
        safe = "".join(c for c in name if c.isalnum() or c in ("-", "_"))
        if not safe:
            raise ValueError("invalid state name")
        path = self.data_dir / f"state-{safe}.json"
        payload = {"ts": now_iso(), "state": state}
        tmp = path.with_suffix(".tmp")
        with self._lock:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(path)

    def load_state(self, name: str) -> dict[str, Any] | None:
        safe = "".join(c for c in name if c.isalnum() or c in ("-", "_"))
        path = self.data_dir / f"state-{safe}.json"
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            return payload.get("state")
        except (json.JSONDecodeError, OSError):
            return None

    def list_backups(self) -> list[dict[str, Any]]:
        result = []
        for path in sorted(self.backup_dir.glob("*"), reverse=True):
            if path.is_file():
                stat = path.stat()
                result.append(
                    {
                        "name": path.name,
                        "size": stat.st_size,
                        "modified": datetime.fromtimestamp(stat.st_mtime).astimezone().isoformat(timespec="seconds"),
                    }
                )
        return result

    def write_backup(self, filename: str, content: bytes | str) -> dict[str, Any]:
        safe_name = Path(filename).name
        if not safe_name or safe_name in {".", ".."}:
            raise ValueError("invalid backup filename")
        path = self.backup_dir / safe_name
        if isinstance(content, str):
            content = content.encode("utf-8")
        with self._lock:
            path.write_bytes(content)
        return {"name": safe_name, "size": len(content), "path": str(path), "ts": now_iso()}

    def _load_recent_events(self) -> None:
        for event in self.tail("events", 500):
            self._memory_events.append(event)

    def recent_events(self, limit: int = 100) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 500))
        return list(self._memory_events)[-limit:][::-1]
