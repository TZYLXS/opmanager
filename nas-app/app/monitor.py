from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any

from .adapters import AdapterError, AuthError
from .config import normalize_base_url, update_device_record
from .rediscover import discover_moved_device
from .storage import Store, now_iso

EVENT_COOLDOWN_SEC = 1800
GENERIC_DEVICE_NAME_RE = re.compile(
    r"^(?:新路由|路由器|router)(?:[-_]?\d{1,3}(?:\.\d{1,3}){3})?$", re.IGNORECASE
)
logger = logging.getLogger("opmanager")


class Monitor:
    """后台定时采集与事件检测。"""

    def __init__(self, config: dict[str, Any], store: Store, adapters: dict[str, Any],
                 report_manager: Any | None = None):
        self.config = config
        self.store = store
        self.adapters = adapters
        self.report_manager = report_manager
        self.interval = max(1, int(config.get("poll_interval_sec", 5)))
        self.weak_rssi = int(config.get("weak_rssi_dbm", -75))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()
        self._latest: dict[str, dict[str, Any]] = {}
        self._baseline: set[str] = set()
        self._cooldown: dict[str, float] = {}
        self._last_error: dict[str, str] = {}
        # 插件安装/升级期间暂停后台采集，避免 agent 重启瞬间误报 poll_error。
        self._paused: dict[str, int] = {}
        self._traffic_synced: set[str] = set()
        self._had_poll_error: set[str] = set()
        self._rediscover_after: dict[str, float] = {}
        self._rediscover_interval = max(15, int(config.get("rediscover_interval_sec", 60)))

        for device_id in adapters:
            cached = store.load_state(f"latest-{device_id}")
            if cached:
                self._latest[device_id] = cached

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="router-monitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def pause(self, device_id: str) -> None:
        with self._lock:
            self._paused[device_id] = self._paused.get(device_id, 0) + 1

    def resume(self, device_id: str) -> None:
        with self._lock:
            remaining = self._paused.get(device_id, 0) - 1
            if remaining > 0:
                self._paused[device_id] = remaining
            else:
                self._paused.pop(device_id, None)

    def is_paused(self, device_id: str) -> bool:
        with self._lock:
            return self._paused.get(device_id, 0) > 0

    def _run(self) -> None:
        # 启动后稍等，避免与 HTTP 服务初始化抢输出。
        if self._stop.wait(1.0):
            return
        while not self._stop.is_set():
            cycle_started = time.monotonic()
            for device_id, adapter in list(self.adapters.items()):
                if not self._device_enabled(device_id) or self.is_paused(device_id):
                    continue
                try:
                    self.poll_now(device_id)
                except Exception as exc:  # 巡检不能因单设备异常退出
                    self._record_poll_error(device_id, exc)
            elapsed = time.monotonic() - cycle_started
            self._stop.wait(max(0.2, self.interval - elapsed))

    def _device_enabled(self, device_id: str) -> bool:
        for dev in self.config.get("devices", []):
            if str(dev.get("id")) == device_id:
                return bool(dev.get("enabled", True))
        return False

    def poll_now(self, device_id: str) -> dict[str, Any]:
        adapter = self.adapters[device_id]
        try:
            data = adapter.collect()
        except Exception as exc:
            if self._maybe_rediscover(device_id, adapter, exc):
                try:
                    data = adapter.collect()
                except Exception as exc2:
                    self._record_poll_error(device_id, exc2)
                    raise
            else:
                self._record_poll_error(device_id, exc)
                raise

        if isinstance(data, dict):
            self._sync_device_name(device_id, data)
            self._sync_device_identity(device_id, data)

        snapshot = {
            "ts": now_iso(),
            "device_id": device_id,
            "ok": True,
            "data": data,
        }
        with self._lock:
            self._latest[device_id] = snapshot
            self._last_error.pop(device_id, None)

        # NAS 重启或断线恢复后的首轮：读取路由器 /tmp 流量临时文件，同步插件时间与周起始。
        plugin_traffic = None
        need_sync = device_id not in self._traffic_synced or device_id in self._had_poll_error
        if need_sync and hasattr(adapter, "get_traffic"):
            try:
                plugin_traffic = adapter.get_traffic()
                if isinstance(plugin_traffic, dict):
                    self.store.save_state(f"plugin-traffic-{device_id}", plugin_traffic)
                    if self.report_manager:
                        self.report_manager.sync_plugin_traffic(device_id, plugin_traffic)
                    self._traffic_synced.add(device_id)
                    self._had_poll_error.discard(device_id)
            except Exception:  # 旧版插件暂无 /api/v1/traffic 或瞬时失败，不影响巡检
                plugin_traffic = None
        if self.report_manager:
            try:
                dev_name = ""
                for dev in self.config.get("devices", []):
                    if str(dev.get("id")) == device_id:
                        dev_name = str(dev.get("name") or dev.get("id") or device_id)
                        break
                self.report_manager.record_poll(
                    device_id, data, device_name=dev_name, plugin_traffic=plugin_traffic,
                )
            except Exception:  # 周报统计不能影响主巡检
                pass

        self.store.append("snapshots", {
            "ts": snapshot["ts"],
            "device_id": device_id,
            "ok": True,
            "online": data.get("online", True),
            "simulated": data.get("simulated", False),
            "summary": self._summary(data),
        })
        self.store.save_state(f"latest-{device_id}", snapshot)
        self._detect_events(device_id, data)
        return snapshot

    @staticmethod
    def _is_generic_name(name: str) -> bool:
        value = str(name or "").strip()
        return not value or bool(GENERIC_DEVICE_NAME_RE.match(value))

    def _sync_device_name(self, device_id: str, data: dict[str, Any]) -> None:
        """把“新路由-IP”以及 Bridge 自动发现时沿用主机名的设备名同步为路由器型号。"""
        device_data = data.get("device") if isinstance(data.get("device"), dict) else {}
        candidate = str(device_data.get("model") or device_data.get("hostname") or "").strip()[:64]
        if not candidate:
            return
        target = next(
            (d for d in self.config.get("devices", []) if str(d.get("id")) == device_id),
            None,
        )
        if target is None:
            return
        current = str(target.get("name") or "").strip()
        hostname = str(device_data.get("hostname") or "").strip()
        auto_bridge_name = (
            str(target.get("note") or "") == "Bridge 自动发现"
            and hostname != ""
            and current == hostname
        )
        if current == candidate or not (self._is_generic_name(current) or auto_bridge_name):
            return
        try:
            update_device_record(device_id, {"name": candidate})
        except Exception as exc:  # noqa: BLE001
            logger.warning("同步设备名称失败 %s: %s", device_id, exc)
            return
        target["name"] = candidate
        adapter = self.adapters.get(device_id)
        if hasattr(adapter, "name"):
            adapter.name = candidate
        device_data["name"] = candidate
        logger.info("设备名称已同步：%s %s -> %s", device_id, current or "(空)", candidate)

    @staticmethod
    def _normalize_identity(value: object) -> str:
        return str(value or "").strip().upper().replace(":", "").replace("-", "")

    @staticmethod
    def _normalize_mac(value: object) -> str:
        raw = str(value or "").strip().upper().replace("-", ":")
        compact = raw.replace(":", "")
        if len(compact) != 12 or any(ch not in "0123456789ABCDEF" for ch in compact):
            return ""
        return ":".join(compact[i:i + 2] for i in range(0, 12, 2))

    def _sync_device_identity(self, device_id: str, data: dict[str, Any]) -> None:
        """每次巡检成功后自动同步节点的 Bridge 身份（LAN MAC / bridge_id）。"""
        device_data = data.get("device") if isinstance(data.get("device"), dict) else {}
        mac = self._normalize_mac(device_data.get("mac") or device_data.get("lan_mac"))
        if not mac:
            return
        bridge_id = self._normalize_identity(mac)
        target = next(
            (d for d in self.config.get("devices", []) if str(d.get("id", "")) == device_id),
            None,
        )
        if target is None:
            return
        old_bridge_id = self._normalize_identity(target.get("bridge_id") or target.get("lan_mac"))
        old_mac = self._normalize_mac(target.get("lan_mac"))
        if old_bridge_id == bridge_id and old_mac == mac:
            return
        # 新身份已被其他设备占用时只告警，不覆盖配置，避免两台设备身份撞车。
        for other in self.config.get("devices", []):
            other_id = str(other.get("id", ""))
            if other_id == device_id:
                continue
            other_ident = self._normalize_identity(other.get("bridge_id") or other.get("lan_mac"))
            if other_ident and other_ident == bridge_id:
                logger.warning(
                    "跳过节点身份自动更新 %s：LAN MAC %s 已被设备 %s 占用",
                    device_id, mac, other_id or "(unknown)",
                )
                return
        try:
            update_device_record(device_id, {"bridge_id": bridge_id, "lan_mac": mac})
        except Exception as exc:  # noqa: BLE001
            logger.warning("同步节点身份失败 %s: %s", device_id, exc)
            return
        target["bridge_id"] = bridge_id
        target["lan_mac"] = mac
        logger.info("节点身份已自动同步：%s %s/%s -> %s/%s",
                    device_id, old_bridge_id or "-", old_mac or "-", bridge_id, mac)
        try:
            self.store.append("audit", {
                "device_id": device_id,
                "action": "sync_identity",
                "params": {
                    "bridge_id": bridge_id,
                    "lan_mac": mac,
                    "previous_bridge_id": old_bridge_id,
                    "previous_lan_mac": old_mac,
                },
                "source": "monitor",
                "status": "success",
            })
        except Exception:  # noqa: BLE001
            pass

    def latest(self, device_id: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            if device_id:
                return self._latest.get(device_id)
            if not self._latest:
                return None
            first = next(iter(self._latest))
            return self._latest[first]

    def all_latest(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return dict(self._latest)

    def _summary(self, data: dict[str, Any]) -> dict[str, Any]:
        clients = data.get("clients", []) or []
        mesh = data.get("mesh", {}) or {}
        agents = mesh.get("agents", []) or []
        return {
            "clients_total": len(clients),
            "clients_online": sum(1 for c in clients if c.get("online", True)),
            "mesh_agents": len(agents),
            "mesh_agents_online": sum(1 for a in agents if a.get("status") == "online"),
            "wan_online": bool((data.get("wan") or {}).get("internet", True)),
        }

    def _emit(self, device_id: str, event_type: str, level: str, message: str,
              subject: str = "", extra: dict[str, Any] | None = None,
              cooldown_key: str = "", cooldown_sec: int = 0) -> None:
        key = f"{device_id}:{event_type}:{subject or message}"
        if cooldown_key:
            key = f"{device_id}:{cooldown_key}"
        now = time.time()
        if cooldown_sec and key in self._cooldown and now - self._cooldown[key] < cooldown_sec:
            return
        self._cooldown[key] = now
        event = {
            "device_id": device_id,
            "type": event_type,
            "level": level,
            "message": message,
            "subject": subject,
        }
        if extra:
            event["extra"] = extra
        self.store.append("events", event)

    def _record_poll_error(self, device_id: str, exc: Exception) -> None:
        # 安装窗口内已经在途的采集失败不记录，避免把重启瞬间当成故障。
        if self.is_paused(device_id):
            return
        message = str(exc) or exc.__class__.__name__
        self._had_poll_error.add(device_id)
        self._traffic_synced.discard(device_id)
        previous = self._last_error.get(device_id)
        self._last_error[device_id] = message
        snapshot = {
            "ts": now_iso(),
            "device_id": device_id,
            "ok": False,
            "error": message,
            "error_type": exc.__class__.__name__,
        }
        with self._lock:
            self._latest[device_id] = snapshot
        self.store.save_state(f"latest-{device_id}", snapshot)
        # 同一错误不重复刷事件；恢复时发一条恢复事件。
        if previous != message:
            self._emit(
                device_id,
                "poll_error",
                "warning",
                f"采集失败：{message}",
                cooldown_key=f"error:{exc.__class__.__name__}",
                cooldown_sec=EVENT_COOLDOWN_SEC,
            )

    def _maybe_rediscover(self, device_id: str, adapter: Any, exc: Exception) -> bool:
        """设备因 DHCP 换 IP 失联时，在同网段按 Token + LAN MAC 自动找回。"""
        if isinstance(exc, AuthError):
            return False
        if getattr(adapter, "adapter_type", "") != "openwrt":
            return False
        token = str(getattr(adapter, "token", "") or "")
        if not token:
            return False
        now = time.monotonic()
        if now < self._rediscover_after.get(device_id, 0.0):
            return False
        self._rediscover_after[device_id] = now + self._rediscover_interval
        target = next(
            (d for d in self.config.get("devices", []) if str(d.get("id", "")) == device_id),
            None,
        )
        if target is None:
            return False
        identity = self._normalize_mac(target.get("lan_mac") or target.get("bridge_id"))
        if not identity:
            return False
        old_base = str(getattr(adapter, "base_url", "") or "")
        base_urls = [str(d.get("base_url") or "") for d in self.config.get("devices", [])]
        new_ip = discover_moved_device(base_urls, token, identity)
        if not new_ip:
            return False
        try:
            new_base = normalize_base_url(new_ip)
        except ValueError:
            return False
        if new_base.rstrip("/") == old_base.rstrip("/"):
            return False
        try:
            update_device_record(device_id, {"base_url": new_base, "gateway_ip": new_ip})
        except Exception as exc2:  # noqa: BLE001
            logger.warning("自动更新设备地址失败 %s: %s", device_id, exc2)
            return False
        target["base_url"] = new_base
        target["gateway_ip"] = new_ip
        adapter.base_url = new_base
        adapter.config["base_url"] = new_base
        self._rediscover_after.pop(device_id, None)
        logger.info("设备地址已自动找回：%s %s -> %s (%s)", device_id, old_base, new_base, identity)
        self._emit(
            device_id,
            "address_changed",
            "info",
            f"设备地址变更：{old_base} -> {new_base}，已自动更新管理地址",
            cooldown_key="address_changed",
        )
        try:
            self.store.append("audit", {
                "device_id": device_id,
                "action": "auto_rediscover",
                "params": {
                    "old_base_url": old_base,
                    "new_base_url": new_base,
                    "lan_mac": identity,
                },
                "source": "monitor",
                "status": "success",
            })
        except Exception:  # noqa: BLE001
            pass
        return True

    def _detect_events(self, device_id: str, data: dict[str, Any]) -> None:
        baseline_key = f"{device_id}:clients"
        initialized = baseline_key in self._baseline
        clients = data.get("clients", []) or []
        current: dict[str, dict[str, Any]] = {}
        for client in clients:
            mac = str(client.get("mac") or client.get("ip") or "").upper()
            if not mac:
                continue
            current[mac] = client

        if initialized:
            previous = self.store.load_state(f"clients-{device_id}") or {}

            # 弱信号只在“新进入弱阈值/进一步恶化”时提醒，避免服务重启后重复告警。
            for mac, client in current.items():
                rssi = client.get("rssi_dbm")
                prev_rssi = (previous.get(mac) or {}).get("rssi_dbm")
                newly_weak = not isinstance(prev_rssi, (int, float)) or prev_rssi > self.weak_rssi
                if (
                    not client.get("wired")
                    and isinstance(rssi, (int, float))
                    and rssi <= self.weak_rssi
                    and newly_weak
                ):
                    name = client.get("name") or mac
                    self._emit(
                        device_id,
                        "weak_signal",
                        "info",
                        f"{name} 信号较弱（{rssi} dBm）",
                        subject=mac,
                        extra={"rssi_dbm": rssi, "ip": client.get("ip")},
                        cooldown_key=f"weak:{mac}",
                        cooldown_sec=EVENT_COOLDOWN_SEC,
                    )

            prev_macs = set(previous.keys())
            cur_macs = set(current.keys())
            for mac in sorted(cur_macs - prev_macs):
                c = current[mac]
                self._emit(
                    device_id, "client_online", "info",
                    f"新终端接入：{c.get('name') or mac}（{c.get('ip', '-')}）",
                    subject=mac, extra={"ip": c.get("ip"), "connection": c.get("connection")},
                )
            for mac in sorted(prev_macs - cur_macs):
                c = previous.get(mac, {})
                self._emit(
                    device_id, "client_offline", "info",
                    f"终端离开：{c.get('name') or mac}（{c.get('ip', '-')}）",
                    subject=mac,
                )
        else:
            self._baseline.add(baseline_key)

        self.store.save_state(f"clients-{device_id}", current)

        wan = data.get("wan") or {}
        if wan and wan.get("internet") is False:
            self._emit(device_id, "wan_down", "critical", "WAN/互联网连接断开",
                       cooldown_key="wan_down", cooldown_sec=300)

        mesh = data.get("mesh") or {}
        for agent in mesh.get("agents", []) or []:
            if agent.get("status") not in {"online", "connected"}:
                self._emit(
                    device_id, "mesh_agent_offline", "warning",
                    f"Mesh 从节点离线：{agent.get('name') or agent.get('id')}",
                    subject=str(agent.get("id", "")),
                    cooldown_key=f"mesh:{agent.get('id')}",
                    cooldown_sec=600,
                )
