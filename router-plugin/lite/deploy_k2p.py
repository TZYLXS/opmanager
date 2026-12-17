#!/usr/bin/env python3
"""Deploy opmanager-lite (standalone Lua HTTP server on :8898) to K2P."""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import k2p

BASE = os.path.dirname(os.path.abspath(__file__))


def step(msg):
    print("[deploy] " + msg, flush=True)


def main():
    c = k2p.connect()
    try:
        with open(os.path.join(BASE, "opm.lua"), "rb") as f:
            lua_data = f.read()
        with open(os.path.join(BASE, "openwrt-manager-lite.init"), "rb") as f:
            init_data = f.read()

        step("upload opm.lua (%d bytes) and syntax check" % len(lua_data))
        k2p.put_bytes(c, "/tmp/opm.lua", lua_data, "0755")
        rc, out, err = k2p.run(c, "lua -e 'assert(loadfile(\"/tmp/opm.lua\"))' && echo SYNTAX_OK")
        print(out.strip(), err.strip(), flush=True)
        if rc != 0 or "SYNTAX_OK" not in out:
            raise SystemExit("syntax check failed")

        step("install /www/opm/opm.lua and init script")
        k2p.put_bytes(c, "/www/opm/opm.lua", lua_data, "0755")
        k2p.put_bytes(c, "/etc/init.d/openwrt-manager-lite", init_data, "0755")
        # Remove legacy uhttpd CGI symlink tree if present.
        k2p.run(c, "rm -rf /www/opm/api")

        step("install LuCI controller, CBI model and status view")
        luci_files = [
            ("luci/controller/openwrt_manager_lite.lua", "/usr/lib/lua/luci/controller/openwrt_manager_lite.lua", "0644"),
            ("luci/model/cbi/openwrt_manager_lite.lua", "/usr/lib/lua/luci/model/cbi/openwrt_manager_lite.lua", "0644"),
            ("luci/view/openwrt_manager_lite/status.htm", "/usr/lib/lua/luci/view/openwrt_manager_lite/status.htm", "0644"),
        ]
        for rel, remote, mode in luci_files:
            with open(os.path.join(BASE, rel), "rb") as f:
                data = f.read()
            k2p.put_bytes(c, remote, data, mode)
            print("  %s -> %s (%d bytes)" % (rel, remote, len(data)), flush=True)
        rc, out, err = k2p.run(c, "rm -rf /tmp/luci-indexcache* /tmp/luci-modulecache/*")
        if out.strip() or err.strip():
            print(out.strip(), err.strip(), flush=True)

        step("ensure /etc/config/openwrt_manager exists (never overwrite token)")
        rc, out, err = k2p.run(c, "test -f /etc/config/openwrt_manager && echo EXISTS || echo MISSING")
        if "MISSING" in out:
            cfg = "config openwrt_manager 'main'\n\toption enabled '1'\n\toption listen '0.0.0.0:8898'\n\toption allow_write '1'\n"
            k2p.put_bytes(c, "/etc/config/openwrt_manager", cfg.encode(), "0600")
        else:
            k2p.run(c, "chmod 600 /etc/config/openwrt_manager")
            print(k2p.run(c, "cat /etc/config/openwrt_manager")[1], flush=True)

        step("enable and restart service")
        rc, out, err = k2p.run(c, "/etc/init.d/openwrt-manager-lite enable; /etc/init.d/openwrt-manager-lite restart; sleep 2; ps w | grep '[o]pm.lua'")
        print(out.strip(), err.strip(), flush=True)

        step("ensure firewall allows TCP 8898 from upstream 192.168.1.0/24")
        fw_cmd = r'''
if ! uci -q show firewall | grep -q "name='openwrt-manager-lite-8898'"; then
  uci add firewall rule >/dev/null
  local_id=$(uci show firewall | grep "firewall\.@rule\[" | tail -n 1 | sed "s/firewall\.\(@rule\[[0-9]*\]\).*/\1/")
  uci set firewall.$local_id.name='openwrt-manager-lite-8898'
  uci set firewall.$local_id.src='wan'
  uci set firewall.$local_id.proto='tcp'
  uci set firewall.$local_id.src_ip='192.168.1.0/24'
  uci set firewall.$local_id.dest_port='8898'
  uci set firewall.$local_id.target='ACCEPT'
  uci commit firewall
  /etc/init.d/firewall reload >/dev/null 2>&1
  echo RULE_ADDED
else
  echo RULE_EXISTS
fi
'''
        print(k2p.run(c, fw_cmd)[1].strip(), flush=True)

        step("router-side health check: http://127.0.0.1:8898/api/v1/health")
        rc, out, err = k2p.run(c, "sleep 1; wget -T 5 -qO- http://127.0.0.1:8898/api/v1/health; echo")
        print(out.strip(), err.strip(), flush=True)
    finally:
        c.close()


if __name__ == "__main__":
    main()