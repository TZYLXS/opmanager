from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .config import ROOT_DIR

ROUTER_PKG_DIR = ROOT_DIR / "router-packages"


class InstallError(Exception):
    """路由器插件一键安装过程中的可展示错误。"""

    def __init__(self, message: str, code: str = "install_error", output: str = ""):
        super().__init__(message)
        self.code = code
        self.output = output


def _run_ssh(host: str, username: str, password: str, remote_command: str,
             input_bytes: bytes | None = None, timeout: float = 60.0) -> tuple[int, str, str, str]:
    sshpass = shutil.which("sshpass")
    ssh = shutil.which("ssh")
    if not sshpass or not ssh:
        raise InstallError("NAS 缺少 sshpass 或 ssh，无法通过 SSH 安装路由器插件", code="ssh_unavailable")
    argv = [
        sshpass, "-e", ssh,
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "LogLevel=ERROR",
        "-o", "ConnectTimeout=8",
        "-o", "PreferredAuthentications=password",
        "-o", "PubkeyAuthentication=no",
        "-o", "NumberOfPasswordPrompts=1",
        f"{username}@{host}",
        remote_command,
    ]
    env = dict(os.environ)
    env["SSHPASS"] = password
    try:
        proc = subprocess.run(
            argv,
            input=input_bytes,
            capture_output=True,
            env=env,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise InstallError(f"SSH 操作超时（{int(timeout)} 秒）", code="ssh_timeout") from exc
    out = (proc.stdout or b"").decode("utf-8", "replace")
    err = (proc.stderr or b"").decode("utf-8", "replace")
    combined = out + (("\n" + err) if err.strip() else "")
    return proc.returncode, out, err, combined.strip()


def _ssh_or_error(host: str, username: str, password: str, remote_command: str,
                  input_bytes: bytes | None = None, timeout: float = 60.0,
                  action: str = "SSH 操作") -> tuple[str, str, str]:
    rc, out, err, combined = _run_ssh(
        host, username, password, remote_command,
        input_bytes=input_bytes, timeout=timeout,
    )
    if rc != 0:
        if rc == 5:
            raise InstallError("SSH 用户名或密码错误，请在接入配置中检查用户名和密码", code="ssh_auth_failed", output=combined)
        if rc == 6:
            raise InstallError("SSH 主机密钥校验失败", code="ssh_hostkey_failed", output=combined)
        if rc == 255:
            raise InstallError(
                f"无法通过 SSH 连接路由器 {username}@{host}:22，请确认路由器已开启 SSH 且 NAS 网络可达",
                code="ssh_failed",
                output=combined,
            )
        raise InstallError(f"{action}失败（rc={rc}）", code="ssh_command_failed", output=combined)
    return out, err, combined


def _extract_section(text: str, name: str) -> str:
    marker = f"__{name}__"
    next_marker = "__REL__" if name == "PM" else ("__VER__" if name == "REL" else "")
    if marker not in text:
        return ""
    part = text.split(marker, 1)[1]
    if next_marker and next_marker in part:
        part = part.split(next_marker, 1)[0]
    return part.strip()


def read_plugin_token(host: str, username: str, password: str) -> str:
    """通过 SSH 读取路由器插件配置中的 token（用于接入已有插件时启用 Bridge/巡检）。"""
    remote = "cat /etc/config/openwrt_manager 2>/dev/null || true"
    out, _err, _combined = _ssh_or_error(
        host, username, password, remote, timeout=20, action="读取路由器插件配置"
    )
    for line in out.splitlines():
        match = re.match(r"^\s*option\s+token\s+(.+?)\s*$", line)
        if not match:
            continue
        value = match.group(1).strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        value = value.strip()
        if value:
            return value
    return ""


def http_register_plugin_token(base_url: str, token: str, current_token: str = "") -> dict[str, Any]:
    """通过插件 HTTP 注册接口下发 Token（默认无 Token 时开放，轮换需携带当前 Token）。"""
    token = validate_plugin_token(token)
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        raise InstallError("设备缺少插件地址 base_url", code="register_invalid_url")
    url = base + "/api/v1/register"
    payload = json.dumps({"token": token}, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8", "Accept": "application/json"}
    if current_token:
        headers["X-Agent-Token"] = str(current_token)
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read().decode("utf-8", "replace")
            obj = json.loads(body or "{}")
            if not isinstance(obj, dict) or not obj.get("ok"):
                raise InstallError("路由器插件注册接口返回失败", code="register_failed", output=body)
            return obj
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        code = ""
        msg = raw
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                code = str(obj.get("code") or "")
                msg = str(obj.get("error") or raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            pass
        if exc.code == 404:
            raise InstallError("路由器插件版本过旧，不支持 HTTP 注册接口", code="register_unsupported", output=raw) from exc
        if exc.code == 409:
            raise InstallError("路由器插件已存在不同的 Token，需要当前 Token 才能轮换或请使用 SSH 下发", code="register_conflict", output=raw) from exc
        if exc.code in (401, 403):
            raise InstallError(f"路由器插件拒绝 Token 轮换（HTTP {exc.code}，{code or 'unauthorized'}）：{msg}", code="register_unauthorized", output=raw) from exc
        raise InstallError(f"路由器插件注册接口失败（HTTP {exc.code}）：{msg}", code="register_failed", output=raw) from exc
    except urllib.error.URLError as exc:
        raise InstallError(f"无法连接路由器插件 {base}：{exc.reason}", code="register_unreachable") from exc
    except (TimeoutError, OSError) as exc:
        raise InstallError(f"连接路由器插件 {base} 超时或失败：{exc}", code="register_timeout") from exc


def validate_plugin_token(token: str) -> str:
    value = str(token or "").strip()
    if not value:
        raise InstallError("API Token 不能为空", code="token_empty")
    if len(value) > 512:
        raise InstallError("API Token 过长", code="token_invalid")
    if any(ord(ch) < 0x21 or ord(ch) > 0x7e for ch in value):
        raise InstallError("API Token 只能包含可打印 ASCII 字符且不能含空白", code="token_invalid")
    return value


def push_plugin_token(host: str, username: str, password: str, token: str) -> dict[str, Any]:
    """把管理端生成的 API Token 下发到已注册路由器的插件配置并重启验证。"""
    token = validate_plugin_token(token)
    quoted_token = shlex.quote(token)
    lines = [
        "set -e",
        "CONF=/etc/config/openwrt_manager",
        "if [ ! -x /usr/bin/openwrt-manager-agent ]; then echo 'plugin_not_installed'; exit 20; fi",
        "if [ ! -f \"$CONF\" ]; then echo 'config_missing'; exit 21; fi",
        f"uci set openwrt_manager.main.token={quoted_token}",
        "uci set openwrt_manager.main.enabled='1'",
        "uci commit openwrt_manager",
        "chmod 600 \"$CONF\" 2>/dev/null || true",
        "/etc/init.d/openwrt_manager enable >/dev/null 2>&1 || true",
        "/etc/init.d/openwrt_manager restart >/dev/null 2>&1 || /etc/init.d/openwrt_manager start >/dev/null 2>&1 || true",
        "sleep 1",
        "READ=$(uci -q get openwrt_manager.main.token 2>/dev/null || true)",
        f"[ \"$READ\" = {quoted_token} ] || {{ echo \"token_readback_mismatch:$READ\"; exit 22; }}",
        "echo 'token_applied'",
    ]
    cmd = "sh -c " + shlex.quote("\n".join(lines))
    rc, out, err, combined = _run_ssh(host, username, password, cmd, timeout=45)
    if rc != 0:
        if rc == 20:
            raise InstallError("路由器尚未安装 openwrt-manager 插件，无法下发 API Token", code="plugin_not_installed", output=combined)
        if rc == 21:
            raise InstallError("路由器缺少 /etc/config/openwrt_manager 配置，无法下发 API Token", code="config_missing", output=combined)
        if rc == 22:
            raise InstallError("API Token 写入路由器后回读不一致", code="token_verify_failed", output=combined)
        if rc == 5:
            raise InstallError("SSH 用户名或密码错误，请在接入配置中检查用户名和密码", code="ssh_auth_failed", output=combined)
        if rc == 255:
            raise InstallError(
                f"无法通过 SSH 连接路由器 {username}@{host}:22，请确认路由器已开启 SSH 且 NAS 网络可达",
                code="ssh_failed",
                output=combined,
            )
        raise InstallError(f"下发 API Token 失败（rc={rc}）", code="token_push_failed", output=combined)
    return {"ok": True, "output": combined.strip()}


def detect_router(host: str, username: str, password: str) -> dict[str, str]:
    remote = (
        "echo __ARCH__; uname -m 2>/dev/null || true; "
        "echo __PM__; command -v opkg 2>/dev/null || true; command -v apk 2>/dev/null || true; "
        "echo __REL__; cat /etc/openwrt_release 2>/dev/null || true; "
        "echo __VER__; /usr/bin/openwrt-manager-agent version 2>/dev/null || true"
    )
    _out, _err, combined = _ssh_or_error(
        host, username, password, remote, timeout=20, action="检测路由器环境"
    )
    arch_raw = _extract_section(combined, "ARCH").splitlines()[0].strip() if _extract_section(combined, "ARCH") else ""
    release = _extract_section(combined, "REL")
    distro_arch = ""
    match_arch = re.search(r"^DISTRIB_ARCH=['\"]?([^'\"\s]+)", release, re.MULTILINE)
    if match_arch:
        distro_arch = match_arch.group(1).strip().lower()
    if arch_raw in {"aarch64", "arm64"}:
        arch = "arm64"
    elif arch_raw in {"armv7l", "armv7", "armv7a", "armv7-a"}:
        arch = "armv7"
    elif distro_arch in {"mips_24kc", "mips_24kec"} or (
        arch_raw in {"mips", "mips_24kc"} and distro_arch.startswith("mips_")
        and not distro_arch.startswith("mipsel")
    ):
        # ath79/generic（如 ZBT WE826-Q / QCA9533，ImmortalWrt 21.02）使用 mips_24kc 大端。
        arch = "mips_24kc"
    elif distro_arch in {"mipsel_24kc", "mipsel_24kec"} or arch_raw in {"mipsel_24kc", "mipsel"} or (
        arch_raw == "mips" and (distro_arch == "" or distro_arch.startswith("mipsel"))
    ):
        # ramips/MT7621 等目标使用 mipsel_24kc 小端。
        arch = "mipsel_24kc"
    else:
        raise InstallError(
            f"不支持的路由器架构：{arch_raw or '未知'}（当前支持 arm64 / armv7 / mipsel_24kc / mips_24kc）",
            code="unsupported_arch",
            output=combined,
        )
    pm_raw = _extract_section(combined, "PM")
    if "opkg" in pm_raw:
        package_manager = "opkg"
    elif "apk" in pm_raw:
        package_manager = "apk"
    else:
        raise InstallError("未在路由器上找到 opkg 或 apk 包管理器", code="unsupported_pkg_manager", output=combined)
    installed_version = _extract_section(combined, "VER")
    return {
        "arch_raw": arch_raw,
        "distro_arch": distro_arch,
        "arch": arch,
        "package_manager": package_manager,
        "release": release,
        "installed_version": installed_version,
    }


def _package_path(arch: str, package_manager: str) -> tuple[Path, str]:
    ext = "ipk" if package_manager == "opkg" else "apk"
    if not ROUTER_PKG_DIR.exists():
        raise InstallError("NAS 应用包内未找到 router-packages 目录", code="package_missing")
    candidates = list(ROUTER_PKG_DIR.glob(f"openwrt-manager-agent_*_{arch}.{ext}"))
    if not candidates:
        raise InstallError(
            f"应用包内缺少 {arch} / {ext} 插件包，请检查打包产物",
            code="package_missing",
        )

    def version_key(path: Path) -> tuple[int, ...]:
        match = re.search(r"openwrt-manager-agent_(\d+(?:\.\d+)*)_", path.name)
        if not match:
            return (0,)
        return tuple(int(part) for part in match.group(1).split("."))

    candidates.sort(key=version_key)
    pkg = candidates[-1]
    match = re.search(r"openwrt-manager-agent_(\d+(?:\.\d+)*)_", pkg.name)
    return pkg, match.group(1) if match else "unknown"


def parse_repo_spec(repo: str) -> str:
    raw = str(repo or "").strip()
    if not raw:
        raise InstallError("未配置更新源仓库", code="repo_invalid")
    raw = raw.rstrip("/")
    if raw.startswith("http://") or raw.startswith("https://"):
        m = re.match(r"^https?://github\.com/([^/]+)/([^/]+?)(?:\.git)?(?:/releases.*)?$", raw)
        if not m:
            raise InstallError("更新源仓库格式应为 owner/repo 或 https://github.com/owner/repo", code="repo_invalid")
        return f"{m.group(1)}/{m.group(2)}"
    if raw.startswith("github.com/"):
        raw = raw[len("github.com/"):]
    if raw.endswith(".git"):
        raw = raw[:-4]
    if not re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", raw):
        raise InstallError("更新源仓库格式应为 owner/repo（例如 TZYLXS/opmanager）", code="repo_invalid")
    return raw


class RepoPackageResolver:
    """从配置的 GitHub 仓库最新 Release 下载匹配架构的插件包。"""

    def __init__(self, repo: str):
        self.repo = parse_repo_spec(repo)
        self._release: dict[str, Any] | None = None
        self._asset_map: dict[str, dict[str, Any]] = {}
        self._sums: dict[str, str] | None = None
        self._cache_dir = Path(tempfile.mkdtemp(prefix="opmanager-update-"))
        self._downloaded: dict[str, tuple[Path, str]] = {}

    def _fetch_json(self, url: str, timeout: float = 20.0) -> Any:
        req = urllib.request.Request(url, headers={
            "User-Agent": "opmanager-nas/1.2",
            "Accept": "application/vnd.github+json",
        })
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")[:300]
            raise InstallError(f"读取更新源仓库 {self.repo} 失败（HTTP {exc.code}）：{body}", code="repo_fetch_failed") from exc
        except Exception as exc:  # noqa: BLE001
            raise InstallError(f"读取更新源仓库 {self.repo} 失败：{exc}", code="repo_fetch_failed") from exc

    def _load_release(self) -> None:
        if self._release is not None:
            return
        data = self._fetch_json(f"https://api.github.com/repos/{self.repo}/releases/latest")
        if not isinstance(data, dict) or not isinstance(data.get("assets"), list):
            raise InstallError(f"更新源仓库 {self.repo} 没有可用的 Release", code="repo_no_release")
        self._release = data
        for asset in data.get("assets", []):
            if isinstance(asset, dict) and asset.get("name") and asset.get("browser_download_url"):
                self._asset_map[str(asset["name"])] = asset

    def _load_sums(self) -> dict[str, str]:
        if self._sums is not None:
            return self._sums
        self._sums = {}
        asset = self._asset_map.get("SHA256SUMS")
        if not asset:
            return self._sums
        try:
            req = urllib.request.Request(str(asset["browser_download_url"]), headers={"User-Agent": "opmanager-nas/1.2"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                text = resp.read().decode("utf-8", "replace")
            for line in text.splitlines():
                parts = line.strip().split()
                if len(parts) >= 2 and re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
                    self._sums[parts[-1].lstrip("*")] = parts[0].lower()
        except Exception:  # noqa: BLE001
            self._sums = {}
        return self._sums

    def get(self, arch: str, package_manager: str) -> tuple[Path, str]:
        self._load_release()
        ext = "ipk" if package_manager == "opkg" else "apk"
        candidates: list[tuple[tuple[int, ...], str, str, dict[str, Any]]] = []
        for name, asset in self._asset_map.items():
            m = re.match(r"^openwrt-manager-agent_(\d+(?:\.\d+)*)_" + re.escape(arch) + r"\." + re.escape(ext) + r"$", name)
            if not m:
                continue
            version = m.group(1)
            candidates.append((tuple(int(x) for x in version.split(".")), version, name, asset))
        if not candidates:
            # 兼容不带版本号的通用命名
            for name, asset in self._asset_map.items():
                if name.endswith(f"_{arch}.{ext}"):
                    candidates.append(((0,), "latest", name, asset))
        if not candidates:
            raise InstallError(
                f"更新源 {self.repo} 最新 Release 中缺少 {arch} / {ext} 插件包",
                code="repo_asset_missing",
            )
        candidates.sort(key=lambda item: item[0])
        _ver_key, version, name, asset = candidates[-1]
        if name in self._downloaded:
            return self._downloaded[name]
        url = str(asset["browser_download_url"])
        target = self._cache_dir / name
        started = time.monotonic()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "opmanager-nas/1.2"})
            with urllib.request.urlopen(req, timeout=20) as resp, open(target, "wb") as fh:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    fh.write(chunk)
                    if time.monotonic() - started > 45.0:
                        raise TimeoutError("下载超过 45 秒仍未完成")
        except Exception as exc:  # noqa: BLE001
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
            raise InstallError(f"下载更新包 {name} 失败：{exc}", code="repo_download_failed") from exc
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
        expected = self._load_sums().get(name)
        if expected and expected != digest:
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
            raise InstallError(f"更新包 {name} SHA256 校验不一致", code="repo_checksum_failed")
        self._downloaded[name] = (target, version)
        return target, version


def install_router_plugin(host: str, username: str, password: str, token: str = "",
                          package_selector: Callable[[str, str], tuple[Path, str]] | None = None) -> dict[str, Any]:
    """通过 SSH 安装/更新路由器插件。

    默认不生成、不写入 API Token：全新安装时插件保持 token 为空，
    待设备在 NAS 管理端注册后再由「一键下发 API Token」写入。
    已存在配置里的 Token 保持不变，避免升级/重装破坏既有注册关系。
    """
    del token  # 兼容旧调用签名；安装阶段不再写 Token。
    logs: list[str] = []
    router = detect_router(host, username, password)
    logs.append(
        f"路由器环境：arch={router['arch']}（{router['arch_raw']}），包管理器={router['package_manager']}"
        + (f"，已装插件={router['installed_version']}" if router["installed_version"] else "，当前未安装插件")
    )

    selector_note = ""
    if package_selector is not None:
        selected = package_selector(router["arch"], router["package_manager"])
        if len(selected) == 3:
            pkg, pkg_version, selector_note = selected
        else:
            pkg, pkg_version = selected
    else:
        pkg, pkg_version = _package_path(router["arch"], router["package_manager"])
    if selector_note:
        logs.append(str(selector_note))
    data = pkg.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    remote_tmp = f"/tmp/{pkg.name}"
    logs.append(f"选择插件包：{pkg.name}（{len(data)} 字节，sha256={digest}）")

    _ssh_or_error(
        host, username, password,
        f"cat > {shlex.quote(remote_tmp)}",
        input_bytes=data, timeout=120, action="上传插件包",
    )
    logs.append(f"已上传到路由器 {remote_tmp}")

    check_cmd = (
        f"F={shlex.quote(remote_tmp)}; "
        "if command -v sha256sum >/dev/null 2>&1; then sha256sum \"$F\"; else wc -c < \"$F\"; fi"
    )
    out, _err, combined = _ssh_or_error(
        host, username, password, check_cmd, timeout=20, action="校验插件包"
    )
    first = out.strip().splitlines()[0].strip() if out.strip() else ""
    hash_match = re.match(r"^([0-9a-fA-F]{64})\s", first + " ")
    if hash_match:
        remote_digest = hash_match.group(1).lower()
        if remote_digest != digest:
            _run_ssh(host, username, password, f"rm -f {shlex.quote(remote_tmp)}", timeout=10)
            raise InstallError("上传后的插件包校验不一致", code="checksum_failed", output=combined)
        logs.append("路由器端 sha256 校验一致")
    elif first.isdigit() and int(first) == len(data):
        logs.append("路由器端文件大小校验一致")
    else:
        raise InstallError("无法校验路由器上的插件包完整性", code="checksum_failed", output=combined)

    if router["package_manager"] == "opkg":
        install_cmd = f"opkg install --force-reinstall --force-depends {shlex.quote(remote_tmp)} 2>&1"
    else:
        install_cmd = f"apk add --allow-untrusted {shlex.quote(remote_tmp)} 2>&1"
    rc, out, err, install_output = _run_ssh(
        host, username, password, install_cmd, timeout=150
    )
    if rc != 0 and router["package_manager"] == "apk":
        fallback_cmd = f"apk add --allow-untrusted --force-reinstall {shlex.quote(remote_tmp)} 2>&1"
        rc2, out2, err2, combined2 = _run_ssh(host, username, password, fallback_cmd, timeout=150)
        install_output = install_output + "\n--- fallback ---\n" + combined2
        rc = rc2
    logs.append(f"安装命令退出码：{rc}")
    if install_output.strip():
        logs.append("安装输出：\n" + install_output.strip()[:4000])
    if rc != 0:
        _run_ssh(host, username, password, f"rm -f {shlex.quote(remote_tmp)}", timeout=10)
        raise InstallError("路由器插件包安装失败", code="install_failed", output="\n".join(logs))

    configure_lines = [
        "set -e",
        "CONF=/etc/config/openwrt_manager",
        "if [ ! -f \"$CONF\" ]; then",
        "  mkdir -p /etc/config",
        "  printf '%s\\n' \"config manager 'main'\" \"\\toption enabled '1'\" \"\\toption listen '0.0.0.0:8898'\" \"\\toption token ''\" \"\\toption allow_write '1'\" \"\\toption log_limit '200'\" \"\\toption firewall_auto '1'\" \"\\toption firewall_whitelist ''\" > \"$CONF\"",
        "fi",
        "uci set openwrt_manager.main.enabled='1'",
        "uci set openwrt_manager.main.listen='0.0.0.0:8898'",
        "uci set openwrt_manager.main.allow_write='1'",
        "uci set openwrt_manager.main.firewall_auto='1'",
        "uci -q get openwrt_manager.main.firewall_whitelist >/dev/null 2>&1 || uci set openwrt_manager.main.firewall_whitelist=''",
        "uci commit openwrt_manager",
        "chmod 600 \"$CONF\" 2>/dev/null || true",
        "rm -f /etc/config/openwrt_manager-opkg",
        "/etc/init.d/openwrt_manager enable >/dev/null 2>&1 || true",
        "/etc/init.d/openwrt_manager restart",
        "sleep 1",
        "/usr/bin/openwrt-manager-agent version",
        f"rm -f {shlex.quote(remote_tmp)}",
    ]
    configure_cmd = "sh -c " + shlex.quote("\n".join(configure_lines))
    out, _err, combined = _ssh_or_error(
        host, username, password, configure_cmd, timeout=40, action="配置并启动路由器插件"
    )
    logs.append("插件已配置并重启：" + out.strip().splitlines()[-1] if out.strip() else "插件已配置并重启")
    if combined.strip():
        logs.append("配置输出：\n" + combined.strip()[:2000])
    return {
        **router,
        "package": pkg.name,
        "package_version": pkg_version,
        "package_sha256": digest,
        "log": "\n".join(logs),
    }