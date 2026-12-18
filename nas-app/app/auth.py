from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import DATA_DIR

AUTH_PATH = DATA_DIR / "auth.json"
COOKIE_NAME = "opm_session"
SESSION_TTL_SEC = 12 * 3600
PBKDF2_ITERATIONS = 600_000
MIN_PASSWORD_LEN = 8
MAX_PASSWORD_LEN = 128
MAX_SESSIONS = 64


class AdminAuthError(Exception):
    """管理端登录认证错误（与路由器适配器 AuthError 区分）。"""

    def __init__(self, message: str, code: str = "auth_error", status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = int(status)


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _b64e(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


def _b64d(value: str) -> bytes:
    return base64.b64decode(value.encode("ascii"), validate=True)


def validate_password_policy(password: str) -> None:
    if not isinstance(password, str) or not password:
        raise AdminAuthError("请输入管理员密码", "weak_password", 400)
    if len(password) < MIN_PASSWORD_LEN or len(password) > MAX_PASSWORD_LEN:
        raise AdminAuthError(
            f"管理员密码长度需为 {MIN_PASSWORD_LEN}-{MAX_PASSWORD_LEN} 个字符",
            "weak_password",
            400,
        )
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in password):
        raise AdminAuthError("管理员密码不能包含控制字符", "weak_password", 400)


class LoginRateLimiter:
    """按来源 IP 限制管理端密码尝试频率，降低在线爆破风险。"""

    def __init__(self, max_failures: int = 5, window_sec: float = 300.0,
                 lock_sec: float = 60.0):
        self.max_failures = int(max_failures)
        self.window_sec = float(window_sec)
        self.lock_sec = float(lock_sec)
        self._lock = threading.Lock()
        self._entries: dict[str, dict[str, Any]] = {}

    def retry_after(self, key: str) -> int:
        now = time.time()
        with self._lock:
            entry = self._entries.get(key)
            if not entry:
                return 0
            blocked_until = float(entry.get("blocked_until") or 0.0)
            if blocked_until > now:
                return max(1, int(math.ceil(blocked_until - now)))
            failures = [t for t in entry.get("failures", []) if now - t <= self.window_sec]
            if failures:
                entry["failures"] = failures
            else:
                self._entries.pop(key, None)
            return 0

    def record_failure(self, key: str) -> None:
        now = time.time()
        with self._lock:
            entry = self._entries.setdefault(key, {"failures": [], "blocked_until": 0.0})
            failures = [t for t in entry.get("failures", []) if now - t <= self.window_sec]
            failures.append(now)
            if len(failures) >= self.max_failures:
                entry["blocked_until"] = now + self.lock_sec
                entry["failures"] = []
            else:
                entry["failures"] = failures

    def record_success(self, key: str) -> None:
        with self._lock:
            self._entries.pop(key, None)


class AuthManager:
    """管理员密码与会话管理（仅 Python 标准库，密码使用 PBKDF2-HMAC-SHA256）。"""

    def __init__(self, path: Path = AUTH_PATH):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._record: dict[str, Any] | None = self._read_record() if self.path.exists() else None
        self._corrupt = self.path.exists() and self._record is None
        self._sessions: dict[str, dict[str, float]] = {}

    def _read_record(self) -> dict[str, Any] | None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return None
            if raw.get("algorithm") != "pbkdf2_sha256":
                return None
            salt = _b64d(str(raw.get("salt") or ""))
            digest = _b64d(str(raw.get("password_hash") or ""))
            iterations = int(raw.get("iterations") or 0)
            if not salt or len(digest) != 32 or iterations < 100_000:
                return None
            return raw
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            return None

    @staticmethod
    def _hash_password(password: str, salt: bytes, iterations: int) -> bytes:
        return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)

    def configured(self) -> bool:
        with self._lock:
            return self.path.exists()

    def corrupt(self) -> bool:
        with self._lock:
            if not self.path.exists():
                self._corrupt = False
                return False
            if self._record is None:
                self._record = self._read_record()
                self._corrupt = self._record is None
            return self._corrupt

    def _write_record(self, password: str, created_at: str | None = None) -> None:
        salt = secrets.token_bytes(16)
        iterations = PBKDF2_ITERATIONS
        digest = self._hash_password(password, salt, iterations)
        record = {
            "version": 1,
            "algorithm": "pbkdf2_sha256",
            "iterations": iterations,
            "salt": _b64e(salt),
            "password_hash": _b64e(digest),
            "created_at": created_at or _now_iso(),
            "updated_at": _now_iso(),
        }
        payload = json.dumps(record, ensure_ascii=False, indent=2) + "\n"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f".auth-{secrets.token_hex(8)}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
        self._record = record
        self._corrupt = False

    def setup(self, password: str) -> None:
        validate_password_policy(password)
        with self._lock:
            if self.path.exists():
                if self._record is None:
                    self._record = self._read_record()
                if self._record is not None:
                    raise AdminAuthError("管理员密码已设置，请直接登录", "already_configured", 409)
                raise AdminAuthError(
                    "认证配置文件损坏，请检查数据目录的 auth.json 后重试",
                    "auth_corrupt",
                    500,
                )
            self._write_record(password)

    def verify_password(self, password: str) -> bool:
        if not isinstance(password, str) or not password:
            return False
        with self._lock:
            if not self.path.exists():
                raise AdminAuthError("尚未设置管理员密码", "not_configured", 409)
            if self._record is None:
                self._record = self._read_record()
            record = self._record
            if record is None:
                self._corrupt = True
                raise AdminAuthError(
                    "认证配置文件损坏，请检查数据目录的 auth.json",
                    "auth_corrupt",
                    500,
                )
            try:
                salt = _b64d(str(record["salt"]))
                expected = _b64d(str(record["password_hash"]))
                iterations = int(record["iterations"])
            except (ValueError, TypeError, KeyError):
                self._corrupt = True
                raise AdminAuthError("认证配置文件损坏", "auth_corrupt", 500) from None
            actual = self._hash_password(password, salt, iterations)
            return hmac.compare_digest(actual, expected)

    def change_password(self, current_password: str, new_password: str) -> None:
        validate_password_policy(new_password)
        with self._lock:
            if not self.verify_password(current_password):
                raise AdminAuthError("当前密码错误", "invalid_current_password", 400)
            if hmac.compare_digest(str(current_password), str(new_password)):
                raise AdminAuthError("新密码不能与当前密码相同", "same_password", 400)
            created_at = str((self._record or {}).get("created_at") or _now_iso())
            self._write_record(new_password, created_at=created_at)
            self._sessions.clear()

    @staticmethod
    def _token_key(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def _prune_sessions(self, now: float) -> None:
        expired = [k for k, v in self._sessions.items() if float(v.get("expires") or 0) <= now]
        for key in expired:
            self._sessions.pop(key, None)
        if len(self._sessions) > MAX_SESSIONS:
            oldest = sorted(self._sessions.items(), key=lambda item: item[1].get("created", 0))
            for key, _ in oldest[: len(self._sessions) - MAX_SESSIONS]:
                self._sessions.pop(key, None)

    def create_session(self) -> str:
        token = secrets.token_urlsafe(32)
        now = time.time()
        with self._lock:
            self._prune_sessions(now)
            self._sessions[self._token_key(token)] = {
                "created": now,
                "expires": now + SESSION_TTL_SEC,
            }
        return token

    def validate_session(self, token: str) -> bool:
        if not token:
            return False
        now = time.time()
        key = self._token_key(token)
        with self._lock:
            entry = self._sessions.get(key)
            if not entry:
                return False
            if float(entry.get("expires") or 0) <= now:
                self._sessions.pop(key, None)
                return False
            entry["expires"] = now + SESSION_TTL_SEC
            return True

    def revoke_session(self, token: str) -> None:
        if not token:
            return
        with self._lock:
            self._sessions.pop(self._token_key(token), None)

    def revoke_all(self) -> None:
        with self._lock:
            self._sessions.clear()