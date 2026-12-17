#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build the pure-Lua opmanager-lite .ipk (architecture: all)."""
import io
import tarfile
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
ROOT = BASE.parent
DIST = ROOT.parent / "dist"
PKG_NAME = "openwrt-manager-lite"
PKG_VERSION = "1.3.9"
MAINTAINER = "QWRT Manager <openwrt-manager@local>"
DESCRIPTION = (
    "QWRT 管理器精简路由插件（Lua + LuCI）：零二进制，监听 8898，"
    "兼容管理端状态采集、应用列表读取与删除、Wi-Fi 配置与 Bridge 菊花链发现注册，"
    "启动自动维护防火墙 8898 放行与来源白名单，"
    "流量统计存于 /tmp 并回写 NAS 管理端，"
    "并在 LuCI 服务菜单提供状态查看与配置页面。"
)

DEFAULT_CONFIG = """config openwrt_manager 'main'
\toption enabled '1'
\toption listen '0.0.0.0:8898'
\toption allow_write '1'
\toption manager_url ''
\toption firewall_auto '1'
\toption firewall_whitelist ''
"""

POSTINST = """#!/bin/sh
[ -n "$IPKG_INSTROOT" ] && exit 0
chmod 600 /etc/config/openwrt_manager 2>/dev/null
chmod 644 /usr/lib/lua/luci/controller/openwrt_manager_lite.lua /usr/lib/lua/luci/model/cbi/openwrt_manager_lite.lua /usr/lib/lua/luci/view/openwrt_manager_lite/status.htm 2>/dev/null
rm -rf /tmp/luci-indexcache* /tmp/luci-modulecache/* 2>/dev/null
/etc/init.d/openwrt-manager-lite enable >/dev/null 2>&1
/etc/init.d/openwrt-manager-lite restart >/dev/null 2>&1
exit 0
"""

PRERM = """#!/bin/sh
[ -n "$IPKG_INSTROOT" ] && exit 0
[ -x /etc/init.d/openwrt-manager-lite ] && /etc/init.d/openwrt-manager-lite stop >/dev/null 2>&1
exit 0
"""

POSTRM = """#!/bin/sh
[ -n "$IPKG_INSTROOT" ] && exit 0
[ -x /etc/init.d/openwrt-manager-lite ] && /etc/init.d/openwrt-manager-lite disable >/dev/null 2>&1
rm -f /tmp/opm-lite/agent.pid
rm -rf /tmp/luci-indexcache* /tmp/luci-modulecache/* 2>/dev/null
exit 0
"""


def tar_bytes(entries):
    buf = io.BytesIO()
    now = int(time.time())
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.GNU_FORMAT) as tf:
        for arc, data, mode in entries:
            info = tarfile.TarInfo(arc)
            info.mode = mode
            info.uid = 0
            info.gid = 0
            info.uname = "root"
            info.gname = "root"
            info.mtime = now
            if data is None:
                info.type = tarfile.DIRTYPE
                info.size = 0
                tf.addfile(info)
            else:
                info.type = tarfile.REGTYPE
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def build():
    opm = (BASE / "opm.lua").read_bytes()
    init = (BASE / "openwrt-manager-lite.init").read_bytes()
    ctrl = (BASE / "luci" / "controller" / "openwrt_manager_lite.lua").read_bytes()
    model = (BASE / "luci" / "model" / "cbi" / "openwrt_manager_lite.lua").read_bytes()
    view = (BASE / "luci" / "view" / "openwrt_manager_lite" / "status.htm").read_bytes()
    cfg = DEFAULT_CONFIG.encode()
    size_kb = max(1, (len(opm) + len(init) + len(cfg) + len(ctrl) + len(model) + len(view)) // 1024)

    data_entries = [
        (".", None, 0o755),
        ("./etc", None, 0o755),
        ("./etc/config", None, 0o755),
        ("./etc/config/openwrt_manager", cfg, 0o600),
        ("./etc/init.d", None, 0o755),
        ("./etc/init.d/openwrt-manager-lite", init, 0o755),
        ("./www", None, 0o755),
        ("./www/opm", None, 0o755),
        ("./www/opm/opm.lua", opm, 0o755),
        ("./usr", None, 0o755),
        ("./usr/lib", None, 0o755),
        ("./usr/lib/lua", None, 0o755),
        ("./usr/lib/lua/luci", None, 0o755),
        ("./usr/lib/lua/luci/controller", None, 0o755),
        ("./usr/lib/lua/luci/controller/openwrt_manager_lite.lua", ctrl, 0o644),
        ("./usr/lib/lua/luci/model", None, 0o755),
        ("./usr/lib/lua/luci/model/cbi", None, 0o755),
        ("./usr/lib/lua/luci/model/cbi/openwrt_manager_lite.lua", model, 0o644),
        ("./usr/lib/lua/luci/view", None, 0o755),
        ("./usr/lib/lua/luci/view/openwrt_manager_lite", None, 0o755),
        ("./usr/lib/lua/luci/view/openwrt_manager_lite/status.htm", view, 0o644),
    ]
    control = tar_bytes([
        ("./control", f"""Package: {PKG_NAME}
Version: {PKG_VERSION}
Depends: lua, luci-base, luci-lib-nixio, libubus-lua, libuci-lua, libiwinfo-lua, luci-lib-jsonc
Section: utils
Priority: optional
Architecture: all
Installed-Size: {size_kb}
Maintainer: {MAINTAINER}
Description: {DESCRIPTION}
""".encode(), 0o644),
        ("./postinst", POSTINST.encode(), 0o755),
        ("./prerm", PRERM.encode(), 0o755),
        ("./postrm", POSTRM.encode(), 0o755),
        ("./conffiles", b"/etc/config/openwrt_manager\n", 0o644),
    ])
    data = tar_bytes(data_entries)
    pkg = tar_bytes([
        ("./debian-binary", b"2.0\n", 0o644),
        ("./control.tar.gz", control, 0o644),
        ("./data.tar.gz", data, 0o644),
    ])
    DIST.mkdir(parents=True, exist_ok=True)
    out = DIST / f"{PKG_NAME}_{PKG_VERSION}_all.ipk"
    out.write_bytes(pkg)
    print(f"生成 {out}（{out.stat().st_size} 字节，opm.lua {len(opm)} 字节）")


if __name__ == "__main__":
    build()