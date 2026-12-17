#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""构建 OpenWrt / QWRT 安装包（.ipk 与 .apk）。

用法：
    python scripts/build_pkg.py            # 用 dist/bin 下已交叉编译好的二进制打包
    python scripts/build_pkg.py --build    # 先调 go 交叉编译再打包

产物：
    dist/openwrt-manager-agent_1.0.0_arm64.ipk
    dist/openwrt-manager-agent_1.0.0_armv7.ipk
    dist/openwrt-manager-agent_1.0.0_arm64.apk
    dist/openwrt-manager-agent_1.0.0_armv7.apk
    dist/SHA256SUMS
"""

import argparse
import hashlib
import io
import os
import shutil
import subprocess
import tarfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
FILES = ROOT / "openwrt" / "files"
LUCI = ROOT / "openwrt" / "luci-app-openwrt-manager"
AGENT = ROOT / "agent"

PKG_NAME = "luci-app-openwrt-manager"
PKG_VERSION = "1.3.7"
PKG_RELEASE = "1"
MAINTAINER = "QWRT Manager <openwrt-manager@local>"
DESCRIPTION = ("QWRT管理器路由插件：向飞牛 NAS 暴露 OpenWRT/QWRT 状态（路由器型号、处理器/SoC、系统版本、"
               "CPU 使用率、内存、连接数、PPE0/PPE1 硬件转发引擎利用率、各网口协商速率与流量、WiFi 与终端），"
               "并支持重启、Wi-Fi 配置、网络唤醒与配置备份；纯静态 Go 二进制，LuCI 管理。")
BINARY = "openwrt-manager-agent"

ARCHS = [
    {
        "name": "armv7",
        "binary": BINARY + "-linux-armv7",
        "ipk_arch": "arm_cortex-a7_neon-vfpv4",
        "apk_arch": "arm_cortex-a7_neon-vfpv4",
        "goarch": "arm",
        "goarm": "7",
    },
    {
        "name": "arm64",
        "binary": BINARY + "-linux-arm64",
        "ipk_arch": "aarch64_cortex-a53",
        "apk_arch": "aarch64_cortex-a53",
        "goarch": "arm64",
        "goarm": "",
    },
    {
        # ramips/MT7621 等 OpenWrt 目标使用 mipsle_24kc 小端（GOARCH=mipsle）。
        # QCA9533 在 ath79/generic 下使用 mips_24kc 大端，见下方独立目标。
        "name": "mipsel_24kc",
        "binary": BINARY + "-linux-mipsel",
        "ipk_arch": "mipsel_24kc",
        "apk_arch": "mipsel_24kc",
        "goarch": "mipsle",
        "goarm": "",
        "gomips": "softfloat",
    },
    {
        # ath79/generic（如 ZBT WE826-Q / QCA9533，ImmortalWrt 21.02）使用 mips_24kc 大端。
        "name": "mips_24kc",
        "binary": BINARY + "-linux-mips",
        "ipk_arch": "mips_24kc",
        "apk_arch": "mips_24kc",
        "goarch": "mips",
        "goarm": "",
        "gomips": "softfloat",
    },
]


def log(msg):
    print("[build] " + msg, flush=True)


def sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def build_go_binaries():
    """交叉编译 linux/arm、linux/arm64（纯静态，CGO 关闭）。"""
    go = shutil.which("go") or str(ROOT.parent.parent / "tools" / "go" / "bin" / "go.exe")
    if not Path(go).exists():
        raise SystemExit("找不到 go，可先设置 PATH 或把工具链放在 D:\\iot\\tools\\go")
    env = dict(os.environ)
    go_root = str(Path(go).resolve().parents[1])
    env.setdefault("GOROOT", go_root)
    env.setdefault("GOCACHE", str(Path(go_root).parent / "gocache"))
    env.setdefault("TMP", str(Path(go_root).parent / "tmp"))
    env.setdefault("TEMP", env["TMP"])
    env["CGO_ENABLED"] = "0"
    env["GOOS"] = "linux"
    (DIST / "bin").mkdir(parents=True, exist_ok=True)
    for a in ARCHS:
        out = DIST / "bin" / a["binary"]
        e = dict(env)
        e["GOARCH"] = a["goarch"]
        if a["goarm"]:
            e["GOARM"] = a["goarm"]
        if a.get("gomips"):
            e["GOMIPS"] = a["gomips"]
        cmd = [go, "build", "-trimpath", "-ldflags", "-s -w", "-o", str(out), "."]
        log("编译 %s：GOOS=linux GOARCH=%s" % (a["name"], a["goarch"]))
        subprocess.check_call(cmd, cwd=str(AGENT), env=e)
    # 梅林老固件（如 R7000 2.6.36 / BCM4709 无 VFP 标志）需要 GOARM=5，单独输出二进制。
    merlin_out = DIST / "bin" / (BINARY + "-linux-armv7-merlin")
    e = dict(env)
    e["GOARCH"] = "arm"
    e["GOARM"] = "5"
    cmd = [go, "build", "-trimpath", "-ldflags", "-s -w", "-o", str(merlin_out), "."]
    log("编译 armv7-merlin（GOARM=5，兼容 R7000 梅林）：GOOS=linux GOARCH=arm")
    subprocess.check_call(cmd, cwd=str(AGENT), env=e)
    log("Go 交叉编译完成")


def copytree(src, dst):
    """把目录内容合并进 dst（保留可执行位）。"""
    for base, dirs, files in os.walk(src):
        rel = os.path.relpath(base, src)
        target = dst if rel == "." else dst / rel
        target.mkdir(parents=True, exist_ok=True)
        for f in files:
            s = Path(base) / f
            t = target / f
            shutil.copy2(s, t)
            mode = s.stat().st_mode & 0o777
            t.chmod(mode)


def stage_tree(arch):
    stage = DIST / "stage" / arch["name"]
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)
    copytree(FILES, stage)
    copytree(LUCI / "root", stage)
    static_src = LUCI / "htdocs" / "luci-static"
    if static_src.exists():
        copytree(static_src, stage / "www" / "luci-static")

    bindir = stage / "usr" / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(DIST / "bin" / arch["binary"], bindir / BINARY)
    (bindir / BINARY).chmod(0o755)
    for script in [
        stage / "etc" / "init.d" / "openwrt_manager",
        stage / "usr" / "libexec" / "rpcd" / "openwrt_manager",
        stage / "etc" / "uci-defaults" / "95-luci-app-openwrt-manager",
    ]:
        if script.exists():
            script.chmod(0o755)
    (stage / "etc" / "config" / "openwrt_manager").chmod(0o600)
    return stage


def all_paths(stage):
    out = []
    for base, dirs, files in os.walk(stage):
        dirs.sort()
        relbase = Path(os.path.relpath(base, stage))
        if str(relbase) != ".":
            out.append((relbase, Path(base), True))
        for f in sorted(files):
            out.append((relbase / f, Path(base) / f, False))
    return out


def tar_bytes(entries, gz=True, mtime=None):
    buf = io.BytesIO()
    mode = "w:gz" if gz else "w"
    with tarfile.open(fileobj=buf, mode=mode, format=tarfile.GNU_FORMAT) as tf:
        for entry in entries:
            if len(entry) == 4:
                arc, src, fmode, isdir = entry
            else:
                arc, src, fmode = entry
                isdir = False
            info = tarfile.TarInfo(arc)
            info.mode = fmode
            info.uid = 0
            info.gid = 0
            info.uname = "root"
            info.gname = "root"
            info.mtime = int(mtime or time.time())
            info.type = tarfile.DIRTYPE if isdir else tarfile.REGTYPE
            if isdir:
                info.size = 0
                tf.addfile(info)
                continue
            if isinstance(src, bytes):
                data = src
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            else:
                data = Path(src).read_bytes()
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def file_mode(rel):
    """Windows 上 stat 模式不可靠，按安装路径显式指定权限位。"""
    s = str(rel).replace("\\", "/")
    if (s.startswith("etc/init.d/") or s.startswith("usr/libexec/rpcd/")
            or s.startswith("etc/uci-defaults/") or s.startswith("usr/bin/")):
        return 0o755
    if s == "etc/config/openwrt_manager":
        return 0o600
    return 0o644


def data_tar(stage, mtime=None):
    entries = [(".", b"", 0o755, True)]
    for rel, p, isdir in all_paths(stage):
        arc = "./" + str(rel).replace("\\", "/")
        if isdir:
            entries.append((arc, b"", 0o755, True))
        else:
            entries.append((arc, p, file_mode(rel), False))
    return tar_bytes(entries, gz=True, mtime=mtime)


def dir_size(stage):
    total = 0
    for rel, p, isdir in all_paths(stage):
        if not isdir:
            total += p.stat().st_size
    return total


def write_ar(members, out):
    with open(out, "wb") as f:
        f.write(b"!<arch>\n")
        for name, data in members:
            name_field = (name + "/").ljust(16)[:16]
            mtime = str(int(time.time())).ljust(12)[:12]
            uid = "0".ljust(6)
            gid = "0".ljust(6)
            fmode = "100644".ljust(8)
            size = str(len(data)).ljust(10)[:10]
            hdr = (name_field + mtime + uid + gid + fmode + size + "`\n").encode()
            f.write(hdr)
            f.write(data)
            if len(data) % 2 == 1:
                f.write(b"\n")


def control_text(arch, size_kb):
    return """Package: {pkg}
Version: {ver}-{rel}
Depends: luci-base
Provides: openwrt-manager-agent
Section: utils
Priority: optional
Architecture: {arch}
Installed-Size: {size}
Maintainer: {maint}
Description: {desc}
 提供 /api/v1/status、/api/v1/action、/api/v1/backup 接口（X-Agent-Token 鉴权），
 并在 LuCI「服务 → QWRT管理器」提供状态查看与配置页面。
""".format(pkg=PKG_NAME, ver=PKG_VERSION, rel=PKG_RELEASE, arch=arch["ipk_arch"],
           size=max(1, size_kb), maint=MAINTAINER, desc=DESCRIPTION)


POSTINST = """#!/bin/sh
[ -n "$IPKG_INSTROOT" ] && exit 0
CONF=/etc/config/openwrt_manager
BIN=/usr/bin/openwrt-manager-agent
chmod 755 "$BIN" /etc/init.d/openwrt_manager /usr/libexec/rpcd/openwrt_manager 2>/dev/null
chmod 644 /etc/uci-defaults/95-luci-app-openwrt-manager 2>/dev/null
chmod 644 /usr/lib/lua/luci/controller/openwrt_manager.lua /usr/lib/lua/luci/model/cbi/openwrt_manager.lua /usr/lib/lua/luci/view/openwrt_manager/status.htm 2>/dev/null
if [ -f "$CONF" ]; then
	chmod 600 "$CONF" 2>/dev/null
fi
rm -rf /tmp/luci-indexcache* /tmp/luci-modulecache/* 2>/dev/null
if [ -z "$(uci -q get 'ucitrack.@openwrt_manager[0].init' 2>/dev/null)" ]; then
	uci add ucitrack openwrt_manager >/dev/null 2>&1
	uci set 'ucitrack.@openwrt_manager[-1].init'='openwrt_manager'
	uci commit ucitrack
fi
if [ -x /etc/init.d/openwrt_manager ]; then
	/etc/init.d/openwrt_manager enable >/dev/null 2>&1
	/etc/init.d/openwrt_manager restart >/dev/null 2>&1
fi
[ -x /etc/init.d/rpcd ] && /etc/init.d/rpcd restart >/dev/null 2>&1
exit 0
"""

PRERM = """#!/bin/sh
[ -n "$IPKG_INSTROOT" ] && exit 0
if [ -x /etc/init.d/openwrt_manager ]; then
	/etc/init.d/openwrt_manager stop >/dev/null 2>&1
fi
exit 0
"""

POSTRM = """#!/bin/sh
[ -n "$IPKG_INSTROOT" ] && exit 0
if [ -x /etc/init.d/openwrt_manager ]; then
	/etc/init.d/openwrt_manager disable >/dev/null 2>&1
fi
rm -f /tmp/openwrt-manager-agent.pid
exit 0
"""


def build_ipk(arch):
    # OpenWrt 23.05+/24.10 的 opkg 以 tar 解析 .ipk（get_header_tar），
    # 外层为 gzip 压缩 tar，内含 debian-binary、control.tar.gz、data.tar.gz。
    stage = stage_tree(arch)
    size_kb = max(1, dir_size(stage) // 1024)
    data = data_tar(stage)
    ctrl_entries = [
        ("./control", control_text(arch, size_kb).encode(), 0o644),
        ("./postinst", POSTINST.encode(), 0o755),
        ("./prerm", PRERM.encode(), 0o755),
        ("./postrm", POSTRM.encode(), 0o755),
        ("./conffiles", b"/etc/config/openwrt_manager\n", 0o644),
    ]
    control = tar_bytes(ctrl_entries, gz=True)
    pkg_entries = [
        ("./debian-binary", b"2.0\n", 0o644),
        ("./control.tar.gz", control, 0o644),
        ("./data.tar.gz", data, 0o644),
    ]
    out = DIST / ("openwrt-manager-agent_%s_%s.ipk" % (PKG_VERSION, arch["name"]))
    out.write_bytes(tar_bytes(pkg_entries, gz=True))
    log("生成 %s（%.1f MB，tar.gz 式 ipk）" % (out.name, out.stat().st_size / 1048576))
    return out


def build_apk(arch):
    stage = stage_tree(arch)
    data = data_tar(stage)
    datahash = hashlib.sha256(data).hexdigest()
    pkginfo = """# Generated by openwrt-manager router-plugin build_pkg.py
pkgname = {pkg}
pkgver = {ver}-r{rel}
pkgdesc = {desc}
url = https://github.com/TZYLXS/FnReader-TRE
arch = {arch}
license = MIT
origin = {pkg}
maintainer = {maint}
builddate = {ts}
size = {size}
datahash = {hash}
depend = luci-base
provides = openwrt-manager-agent
""".format(pkg=PKG_NAME, ver=PKG_VERSION, rel=PKG_RELEASE, desc=DESCRIPTION,
           arch=arch["apk_arch"], maint=MAINTAINER, ts=int(time.time()),
           size=dir_size(stage), hash=datahash)

    ctrl_entries = [
        (".PKGINFO", pkginfo.encode(), 0o644),
        (".post-install", POSTINST.encode(), 0o755),
        (".pre-deinstall", PRERM.encode(), 0o755),
        (".post-deinstall", POSTRM.encode(), 0o755),
    ]
    control = tar_bytes(ctrl_entries, gz=True)
    out = DIST / ("openwrt-manager-agent_%s_%s.apk" % (PKG_VERSION, arch["name"]))
    with open(out, "wb") as f:
        f.write(control)
        f.write(data)
    log("生成 %s（%.1f MB）" % (out.name, out.stat().st_size / 1048576))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--build", action="store_true", help="先交叉编译 Go 二进制")
    args = ap.parse_args()
    if args.build:
        build_go_binaries()
    for a in ARCHS:
        if not (DIST / "bin" / a["binary"]).exists():
            raise SystemExit("缺少二进制 dist/bin/%s，加 --build 或先编译" % a["binary"])
    DIST.mkdir(parents=True, exist_ok=True)
    outputs = []
    for a in ARCHS:
        outputs.append(build_ipk(a))
        outputs.append(build_apk(a))
    sums = DIST / "SHA256SUMS"
    lines = []
    for p in sorted(outputs):
        lines.append("%s  %s" % (sha256_file(p), p.name))
    sums.write_text("\n".join(lines) + "\n", encoding="utf-8")
    log("校验和写入 %s" % sums.name)
    for line in lines:
        print("  " + line)


if __name__ == "__main__":
    main()