# opmanager-lite

给闪存很小（例如 Phicomm K2P 仅 1.2MB overlay）的 OpenWrt/QWRT 路由器用的纯 Lua 精简插件。
不依赖 Go 二进制，全部代码在 `opm.lua`（约 120KB），直接以独立 HTTP 服务监听 `0.0.0.0:8898`，
与管理端（飞牛 NAS）及上级/下级 Go 插件保持同一套 `/api/v1/*` 与 `X-Agent-Token` 协议。
同时提供 LuCI 界面：在「服务 → QWRT管理器 Lite」查看运行状态、最近日志并修改配置。

## 功能

- `/api/v1/health` 免鉴权健康检查（返回 `bridge: true`）。
- `/api/v1/register` 首次注册写入 Token；已有 Token 时仅允许携带当前 Token 轮换。
- `/api/v1/status`：设备信息、CPU/内存/存储/conntrack、WAN、USB_WAN、网口速率与流量、
  转发特性（Flow offloading / Fullcone / TCP 拥塞控制 / fastpath）、Wi-Fi 与无线终端、有线终端。
- `/api/v1/network`、`/api/v1/traffic`、`/api/v1/packages`、`/api/v1/bridge/identity`、`/api/v1/bridge/peers`。
- `/api/v1/packages/remove`：按包名卸载应用（opkg remove / apk del，需 `allow_write=1`）。
- 应用列表：`/api/v1/packages` 直接读取 `/usr/lib/opkg/status` 或 `/lib/apk/db/installed`（无匹配文件时回退
  `opkg list-installed` / `apk list --installed`），返回 `{ok,manager,count,packages:[{name,version,arch,description}]}`。
- 流量统计：从 `/proc/net/nf_conntrack` 增量统计每个终端的上下行字节，写入 `/tmp/opm-lite/traffic.json`
  （每周一 00:00 刷新、文件上限 300KB）；配置 `manager_url` 后每 30 秒及停服时通过
  `POST /api/plugin/traffic-backup` 回写管理端，路由器重启导致 `/tmp` 清空后会自动从管理端恢复本周统计。
- `/api/v1/action`：`reboot`、`wifi_reload`、`set_wifi`、`set_lan`（支持 `dry_run`）。
- Bridge 菊花链：用共享 Token 扫描 LAN /24 的 8898 端口，返回所有授权节点与 `base_url`，
  供管理端自动注册（管理端把顶层路由器加入设备列表后执行 Bridge 发现/自动注册）。
- LuCI 界面：位于「服务 → QWRT管理器 Lite」，支持启用/禁用服务、修改监听地址与访问令牌、
  开关写操作、配置启动自动放行防火墙与来源白名单、查看运行状态/进程 PID/最近日志，以及重启插件服务。
- 自动防火墙：插件启动时维护专用 UCI 防火墙规则（`openwrt-manager-lite-<端口>`）。白名单为空时
  创建单条规则放行 WAN 侧 TCP 8898（等价 `0.0.0.0/0`）；填写 IP/CIDR 后按白名单逐条生成 `src_ip`
  规则，并在 HTTP 接口层校验来源 IP（本机回环始终允许）。关闭 `firewall_auto` 会清理本插件创建的规则。

## 依赖

`lua`、`luci-lib-nixio`、`libubus-lua`、`libuci-lua`、`libiwinfo-lua`、`luci-lib-jsonc`、
`ubus`、`uci`、`iwinfo`、`ip`、`swconfig`、`ethtool`、`iptables` 等固件自带组件。
不需要 `uhttpd_lua.so`，也不依赖 uhttpd CGI（QWRT 的 uhttpd CGI 会丢弃 `X-Agent-Token` 自定义头）。

## 部署

```sh
# 直接部署到 K2P（需要本机可 SSH 到 192.168.9.1，账号 root / 密码 password）
python deploy_k2p.py

# 或安装纯 Lua 通用架构 ipk（任选其一）
opkg install openwrt-manager-lite_1.3.9_all.ipk
```

部署脚本会：

1. 上传 `/www/opm/opm.lua` 与 `/etc/init.d/openwrt-manager-lite`；
2. 保留现有 `/etc/config/openwrt_manager` 与 Token，不覆盖；
3. 启动 procd 服务 `/usr/bin/lua /www/opm/opm.lua serve`；
4. 插件启动时自动维护防火墙 8898 放行规则（优先按配置的 `firewall_whitelist` 生成白名单规则）；
5. 在本机执行 health 检查。

## 配置

`/etc/config/openwrt_manager`：

```
config openwrt_manager 'main'
	option enabled '1'
	option listen '0.0.0.0:8898'
	option allow_write '1'
	option firewall_auto '1'
	option firewall_whitelist ''
	option manager_url 'http://10.5.4.70:8891'
	option token '与上级路由器/管理端一致的共享 Token'
```

`manager_url` 为 NAS 管理端地址，例如 `http://10.5.4.70:8891`；留空时不回写/恢复流量统计。
配置后 Lite 会在停服时执行 `opm.lua pushback` 把 `/tmp/opm-lite/traffic.json` 回写管理端，运行中每 30 秒回写一次；
路由器重启导致 `/tmp` 丢失后，插件首次状态请求会自动从管理端拉回本周流量统计。

`firewall_auto` 默认 `1`。`firewall_whitelist` 留空表示放行全部来源（`0.0.0.0/0`）；
需要限制来源时填写 IP 或 CIDR，多个用逗号分隔，例如 `10.5.4.70,192.168.1.0/24`。
配置可通过 LuCI 页面修改，保存并应用后会自动重启插件并重建规则。

首次部署 Token 为空，可由管理端通过 `/api/v1/register` 下发；随后在管理端对顶层路由器执行
“Bridge 发现并自动注册”，本机及同 Token 的其他节点会自动出现在管理端设备列表中。
日志位于 `/tmp/opm-lite/agent.log`，端口计数缓存位于 `/tmp/opm-lite/ports.state`。

## 构建 ipk

```sh
python build_ipk.py
# 输出 ../dist/openwrt-manager-lite_1.3.9_all.ipk
```

## 说明

- 精简版不采集 PPE 硬件转发引擎细项（`hnat.supported=false`、`ppe=[]`），管理端可容错显示；
  `backup`、`install` 应用下发、`set_wan`、`wol`、`bind_client`、`unbind_client` 等重量级动作未实现。
- 流量统计与 Go 版结构一致（`clients` 为 MAC 到 `{rx_bytes,tx_bytes,last_seen}` 的映射），由管理端周报按轮询增量汇总；
  与 Go 版不同，Lite 版额外支持主动回写管理端备份并在重启后恢复。
- K2P 原固件的 `eth0/br-lan` MAC 为随机本地管理地址（`addr_assign_type=1`），为避免重启后
  Bridge ID 变化，`opm.lua` 在检测到随机 MAC 时自动回退使用 `eth1` 的硬件永久 MAC 作为设备标识。