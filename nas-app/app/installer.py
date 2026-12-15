from __future__ import annotations

import hashlib
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any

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
    if arch_raw in {"aarch64", "arm64"}:
        arch = "arm64"
    elif arch_raw in {"armv7l", "armv7", "armv7a", "armv7-a"}:
        arch = "armv7"
    else:
        raise InstallError(
            f"不支持的路由器架构：{arch_raw or '未知'}（当前支持 arm64 / armv7）",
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
    release = _extract_section(combined, "REL")
    installed_version = _extract_section(combined, "VER")
    return {
        "arch_raw": arch_raw,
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


def install_router_plugin(host: str, username: str, password: str, token: str) -> dict[str, Any]:
    logs: list[str] = []
    router = detect_router(host, username, password)
    logs.append(
        f"路由器环境：arch={router['arch']}（{router['arch_raw']}），包管理器={router['package_manager']}"
        + (f"，已装插件={router['installed_version']}" if router["installed_version"] else "，当前未安装插件")
    )

    pkg, pkg_version = _package_path(router["arch"], router["package_manager"])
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
        "  printf '%s\\n' \"config manager 'main'\" \"\\toption enabled '1'\" \"\\toption listen '0.0.0.0:8898'\" \"\\toption token ''\" \"\\toption allow_write '1'\" \"\\toption log_limit '200'\" > \"$CONF\"",
        "fi",
        "uci set openwrt_manager.main.enabled='1'",
        "uci set openwrt_manager.main.listen='0.0.0.0:8898'",
        f"uci set openwrt_manager.main.token={shlex.quote(token)}",
        "uci set openwrt_manager.main.allow_write='1'",
        "uci commit openwrt_manager",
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