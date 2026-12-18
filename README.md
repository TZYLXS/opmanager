# QWRT管理器（opmanager）

面向刷了 QWRT/OpenWrt 的路由器与飞牛 fnOS NAS 的本地管理套件：路由器端安装轻量插件（Go Agent + LuCI 页面），NAS 端安装「QWRT管理器」/「QWRT管理器-ARM64」应用（端口 8891），实时采集并展示路由器状态，支持多路由器管理、重启、WAN/LAN 网络设置（PPPoE/DHCP/AP/Static IP/USB_WAN、LAN 地址、DHCP 网段、DNS）、修改 Wi-Fi（信道/加密方式）、管理端 AC 批量下发 2.4G/5G Wi-Fi（名称/密码/加密方式）、Wi-Fi 重载、终端 MAC 绑定静态 IP、每周流量报告（扫码查看）、应用列表与批量下发安装包、WoL 唤醒、配置备份，以及按更新源仓库一键通过 SSH 给 QWRT/OpenWRT 安装或更新路由器插件；插件默认不带 API Token，设备注册后由管理端一键下发/轮换 Token；同一局域网内所有安装插件的 WRT 设备使用同一 Token 时，可通过 Bridge 菊花链自动发现并注册到 NAS 管理端。

已在以下环境实测通过：

- 路由器：360T7（Qihoo 360T7 / MediaTek MT7981 / 2 核 Cortex-A53），QWRT R25.9.18（OpenWrt 24.10.2，kernel 6.6.106，aarch64）
- 路由器：ZBT WE826-Q（QCA9533），ImmortalWrt 21.02.7（ath79/generic，mips_24kc 大端）
- 路由器：Netgear R7000，ASUSWRT-Merlin（BCM4709 / ARMv7，插件使用 GOARM=5 构建，支持只读识别与展示 USB-WAN）
- NAS：飞牛 fnOS，应用名 `QWRT管理器`（x86 包名 `opmanager`，版本 1.8.0）/ `QWRT管理器-ARM64`（ARM 包名 `opmanager-arm64`，版本按 X.X.9 规则为 1.8.9），端口 8891；标准版强制由 fnOS 专用用户 `opmanager` 运行（`config/privilege` 为 `run-as: package` + 运行时 `server/edition=package` 双重校验，拒绝 root 启动），另提供 `-root` 兼容版（`run-as: root`，独立标记）

## 组成

| 组件 | 路径 | 说明 |
| --- | --- | --- |
| 路由器插件源码 | `router-plugin/agent` | Go 编写的 `openwrt-manager-agent`，监听 `0.0.0.0:8898`；1.3.0 新增 Bridge 身份/局域网发现接口，1.3.1 修复 MIPS 处理器型号解析（QCA9533 显示 `MIPS 24Kc V7.4`），1.3.3 新增 swconfig 交换机端口采集（QCA9533 显示 LAN1-LAN4 与协商速率），并支持独立 WAN 口（如 eth1）作为 WAN 端口展示；1.3.4 新增 USB_WAN 接口/速率/流量采集、`kmod-usb-net-rndis` 探测与 WAN 设置 USB_WAN 模式，并采集 Flow offloading / 全锥形 NAT / TCP 拥塞控制算法；1.3.5 移除安装时自动生成 Token（默认无 Token，健康接口返回 `token_configured`），新增 `/api/v1/register` 首次注册与携带当前 Token 的轮换接口；1.3.6 插件启动时自动维护 OpenWrt 防火墙 TCP 8898 放行规则（默认放行 `0.0.0.0/0`，可通过 `firewall_whitelist` 配置 IP/CIDR 白名单并在 HTTP 层校验来源），状态接口返回 `firewall_auto` / `firewall_whitelist`；1.3.7 新增 `/api/v1/packages/remove` 应用卸载、读取 `/usr/lib/opkg/status` 补全应用架构、ASUSWRT-Merlin USB-WAN 只读采集与无 opkg/apk 平台识别，并提供 GOARM=5 的 `armv7-merlin` 构建适配无 VFP 的 BCM4709 |
| 路由器插件安装包 | `dist/openwrt-manager-agent_1.3.7_*.ipk/.apk` | arm64/armv7/mipsel_24kc/mips_24kc 的 opkg/apk 包，已内置进 NAS 供一键安装 |
| Lite 插件源码 | `router-plugin/lite` | 纯 Lua 零二进制精简插件（K2P 等小闪存设备用），`1.3.9-lite`：监听 8898、自动维护防火墙 8898 白名单、支持 `/api/v1/packages` 读取 opkg/apk 应用列表及 `/api/v1/packages/remove` 卸载应用、终端流量统计写入 `/tmp/opm-lite/traffic.json` 并定期/停服回写管理端、重启 /tmp 丢失后自动从管理端恢复；LuCI「服务 → QWRT管理器 Lite」可配置管理端地址 `manager_url` |
| NAS 应用源码 | `nas-app/` | Python 标准库后端 + 原生前端，无第三方依赖（一键安装使用 NAS 自带的 sshpass + ssh） |
| NAS 安装包 | `dist/opmanager_1.8.0_x86_64.fpk`、`dist/opmanager-arm64_1.8.9_arm64.fpk` | 标准版已签名 fnOS FPK：`config/privilege` 为 `run-as: package` + `username/groupname: opmanager`，内置 `server/edition=package`，常驻服务强制以专用用户运行（内含 1.3.7 四架构八包 + `openwrt-manager-lite_1.3.9_all.ipk`；x86 清单版本 1.8.0，ARM 清单版本按 X.X.9 规则为 1.8.9） |
| NAS root 兼容版 | `dist/opmanager_1.8.0-root_x86_64.fpk`、`dist/opmanager-arm64_1.8.9-root_arm64.fpk` | root 兼容版已签名 FPK：`config/privilege` 为 `run-as: root` + `server/edition=root`，其余代码与标准版一致，适用于旧环境或需要 root 的场景（发布在 GitHub 仓库 Release） |
| 跨网段中继 | `scripts/tcp_relay.py` | 仅在 NAS 无法直达路由器 LAN 时临时使用 |

## 已展示指标

- 设备信息：路由器型号、处理器型号、系统版本（固件/OpenWrt/内核/架构）、运行时长、LAN IP/MAC
- 系统资源：CPU 使用率（总体及分核）、可用/已用内存、存储占用、连接数（conntrack/sockstat），并展示实际物理网口数量与连接状态（RJ45 图标，已连接绿色、未连接灰色）
- 首页布局：左右独立列；左列依次为「WAN / 上联」（WAN 网关命中已纳管上游路由器时显示「上级设备：设备名 IP」，顶端设备不显示；存在 USB 接口时在块内合并展示「USB_WAN」，无 USB 网卡显示未接入）、「转发与网络特性」（Flow offloading / 全锥形 NAT / TCP 拥塞控制）、「HNAT / PPE 使用率」；右列为「系统资源」、「设备信息」
- HNAT：PPE0 / PPE1 使用率与绑定统计
- 网口：每个网口（lan1/lan2/lan3/wan/eth0/br-lan/ra0/rax0）的链路状态、协商速率、双工、MAC/IP、收发字节/包数、错包(收/发累计值)、实时收发速率
- 流量与终端：WAN 信息（兼容 OpenWrt 24.10 route JSON 的 `nexthop` 网关字段，互联网状态准确）、Wi-Fi（2.4G/5G SSID、信道、加密、客户端数）、在线终端（DHCP 租约仅用于补全信息，活跃终端的判定依据为 Wi-Fi 关联列表与 br-lan ARP，避免把历史租约误判为有线设备）、每个终端累计下行/上行流量（基于 conntrack 字节增量，持久化到路由器 `/tmp/openwrt-manager-traffic.json`，每周一 00:00 刷新，文件上限 300KB）、Mesh 信息
- 流量恢复：NAS 离线或重启后自动读取路由器临时文件，并按插件时间同步与刷新统计；Lite 插件先写入 `/tmp/opm-lite/traffic.json` 作为内存统计，定期/停服回写 NAS 管理端备份（`plugin-traffic-<设备>`），路由器重启导致 /tmp 清空后按 `manager_url` 自动从管理端恢复本周累计流量
- 节点身份自动同步：每次巡检成功自动把插件上报的 LAN MAC / bridge_id 回写设备配置，节点硬件更换或身份变化无需手工改配置；发现新身份已被其他设备占用时只告警不覆盖
- 设备地址自动找回：OpenWrt/QWRT 设备因 DHCP 更换 IP 导致失联时，按 Token + LAN MAC 在同一 `/24` 网段扫描 8898 端口并自动更新管理地址（60 秒最小间隔，避免冲突）
- 顶部操作提示：成功提示 5 秒、错误提示 8 秒自动消失，新的提示会重置计时器
- 每周流量报告：按自然周汇总每个终端的上下行流量与在线时长，生成独立 HTML 报告，页面展示二维码可扫码查看，报告保存 48 小时后自动清理
- 自适应界面：宽屏 3 列卡片/双栏面板，窄窗口自动降为 2 列或单列，表格在面板内横向滚动，不出现页面变形
- 菜单拆分：总览 / 网口与流量 / Wi-Fi 与操作 / WAN/LAN设置 / 应用管理 / 终端 / 事件 / 审计 / 备份 / 接入 共 10 个独立菜单
- WAN/LAN 设置：读取路由器 `/etc/config/network` 与 `/etc/config/dhcp` 当前配置，「WAN 设置」支持切换 WAN 模式（PPPoE 账号/密码、DHCP、AP 关闭 WAN 协议、Static IP 地址/掩码/网关/DNS，以及探测到 `kmod-usb-net-rndis` 时的 USB_WAN 模式）、修改 LAN 地址与子网掩码、DHCP 服务开关与起止 IP 网段/租期、LAN DNS 服务器；保存需确认并记录审计，修改 LAN 地址后 NAS 自动更新该设备管理地址并在网络重载期间暂停巡检
- 应用管理：“全部设备（总览）”聚合菊花链全部设备的应用列表，支持设备列、架构下拉筛选、搜索、单设备删除按钮及卸载接口；选择单台设备时显示该设备应用；安装包支持 .ipk / .apk / .opk 全选或单选路由器批量下发安装
- 事件与审计：后台定时轮询（默认 5 秒）、终端上下线/WAN 断开等事件、写操作/接入配置保存/插件安装/应用下发审计（参数脱敏）、配置备份记录

## 操作能力

- 重启路由器（需确认）
- WAN 设置：`set_wan` 动作，支持 `mode=pppoe`（username/password，密码留空保留已保存值）、`dhcp`、`ap`（proto=none）、`static`（ipaddr/netmask/gateway/dns_servers）、`usb_wan`（启用 network.USB_WAN -> usb0 DHCP、加入 WAN 防火墙区域并停用原以太网 WAN）；写入 UCI 后重载 network
- LAN 设置：`set_lan` 动作，支持 ipaddr/netmask、dhcp_enabled、dhcp_start/dhcp_end（自动换算为 dnsmasq start/limit）、leasetime、dns_servers（写入 dnsmasq 自定义上游 DNS，留空清除）；修改 LAN 地址会延迟重载网络并自动更新 NAS 管理地址
- 修改 Wi-Fi：band / ssid / channel / encryption / enabled / key（需确认）；信道为按 2.4G / 5G 频段分列的下拉菜单，加密方式与信道并排可选（无加密（开放）/ WPA2-PSK / WPA2/WPA3 混合 / WPA3-SAE / WPA/WPA2 混合 / WPA-PSK）
- 管理端批量下发 Wi-Fi（AC 集中配置）：仅在顶部下拉选择“全部设备（总览）”时显示该面板，选择某一台具体设备时自动隐藏；勾选多台已注册设备，一次填入 2.4G / 5G 的 Wi-Fi 名称、密码与加密方式并批量写入各路由器 UCI wireless、执行 wifi reload；无 5G 射频的设备会单独报告 5G 失败而不影响其 2.4G 下发
- 删除设备：在「接入」页选择具体路由器后点击“删除当前设备”，从管理端移除该设备注册记录并清理 `device.env` 中对应密码/Token（仅管理端操作，不修改路由器配置）
- Wi-Fi 重载（需确认）
- 终端 MAC 绑 IP：终端列表提供绑定/解绑按钮，同步写入路由器静态 DHCP（`config host`）并重载 dnsmasq
- 每周流量报告：终端页生成并展示二维码与报告链接，报告有效期 48 小时
- WoL 网络唤醒（指定 MAC，由路由器发送广播魔术包）
- 配置备份：下载并保存路由器配置 tar.gz 到 NAS 数据目录 `backups/`（需确认）
- 添加 / 更新路由器：在「接入」菜单填写 IP 与连接密钥（路由器 root 登录密码），可添加新设备、保存当前设备配置或批量测试已配置设备与表单 IP；「连接密钥」用于 SSH 安装插件 / 回退下发 Token。插件默认不带 API Token，安装后保持无 Token；设备注册（添加/保存）后在「API Token 下发」面板点击「一键下发 API Token」，管理端通过插件 `/api/v1/register`（默认无 Token 时可首次注册）或回退 SSH 写入并重启/验证；可勾选「轮换 Token」为所选设备生成新的共享 Token；新建设备若使用默认名「新路由-IP」，首次采集成功后自动同步为路由器上报型号（无型号时用主机名），自定义名称保持不变
- Bridge 菊花链：同一局域网内所有安装插件且使用同一 Token 的 WRT 设备，添加其中一台作为种子后会自动通过插件 `/api/v1/bridge/peers` 递归发现并注册其余设备；接入页另有「Bridge 菊花链」面板，支持「发现局域网设备」预览与「全部添加」手动全加，自动发现设备统一写入共享 Token
- 一键更新：可配置更新源仓库（`owner/repo`，默认 `TZYLXS/opmanager`），勾选全部或单台设备后从仓库最新 Release 下载匹配架构/包管理器的插件包并依次 SSH 安装验证；若更新源资产下载失败或超过 45 秒未完成，自动回退使用 NAS 应用内置的最新插件包并在结果日志中标注
- 一键安装/更新路由器插件：使用接入配置里的用户名、连接密钥（SSH 密码）与网关 IP，通过 SSH（22 端口）自动识别 arm64/armv7/mipsel_24kc/mips_24kc 与 opkg/apk，优先使用 FPK 内置的完整 1.3.7 四架构八包（不依赖 GitHub，内置包缺失时才访问更新源仓库），FPK 同时内置 Lite `1.3.9` 通用 ipk 供小闪存设备手动选用；上传应用内置插件包、配置开机自启并重启（不再自动生成/写入 Token，新装插件默认无 Token，待注册后一键下发），随后立即巡检验证；已有 Token 时仍按 Token 验证

## 路由器端安装

路由器为 aarch64 时：

```sh
opkg install openwrt-manager-agent_1.3.7_arm64.ipk
/etc/init.d/openwrt_manager enable
/etc/init.d/openwrt_manager start
```

插件会安装：

- `/usr/bin/openwrt-manager-agent`
- `/etc/init.d/openwrt_manager`
- `/etc/config/openwrt_manager`（含监听地址、令牌、写操作开关）
- LuCI 菜单与页面：服务 -> QWRT管理器

令牌位于 `/etc/config/openwrt_manager` 的 `option token`，默认安装为空（无 Token），API 请求需带请求头 `X-Agent-Token`。`GET /api/v1/health` 无需鉴权并返回 `token_configured`；`POST /api/v1/register` 在 Token 为空时允许首次注册写入 Token，已配置 Token 后必须携带当前 `X-Agent-Token` 才允许轮换。

LuCI 页面可查看运行状态、监听地址、令牌、最近操作与日志；修改令牌后需重启服务。

## NAS 端安装与配置

1. 在 fnOS 应用中心安装 `opmanager_1.8.0_x86_64.fpk`（ARM 设备安装 `opmanager-arm64_1.8.9_arm64.fpk`）。
2. 访问 `http://<NAS IP>:8891/`，首次使用先设置管理员密码（至少 8 位），登录后再在「接入」菜单填写路由器 IP 与连接密钥（路由器 root 登录密码），点击「添加新设备」或「保存」，然后在「API Token 下发」面板勾选设备并点击「一键下发 API Token」；「批量测试」可验证已配置设备与表单 IP 是否可达、Token 是否有效。
3. 在「接入」菜单点击「一键更新选中设备」即可按更新源仓库的最新 Release 通过 SSH 安装或更新路由器插件（需路由器开启 SSH，NAS 可访问 22 端口）；也可单独保存接入配置后使用单台安装接口。插件包默认内置在 NAS 应用中，更新源可在同页配置。
4. 也可手工编辑数据目录 `/vol2/@appdata/opmanager/config.json`，设备项示例：

```json
{
  "host": "0.0.0.0",
  "port": 8891,
  "poll_interval_sec": 5,
  "devices": [
    {
      "id": "qwrt-360t7",
      "name": "360T7 (QWRT)",
      "adapter": "openwrt",
      "base_url": "http://192.168.1.1:8898",
      "enabled": true
    }
  ]
}
```

5. 手工写入令牌环境变量文件 `/vol2/@appdata/opmanager/device.env`（权限 600）：

```sh
RM_TOKEN_QWRT_360T7='<路由器 /etc/config/openwrt_manager 中的 token>'
```

环境变量命名规则：`RM_TOKEN_<设备ID大写，非字母数字转下划线>`，密码对应 `RM_PASSWORD_<设备ID>`。启动脚本用 `set -a` 自动导出，子进程可读取；通过「接入」菜单保存时会自动原子更新该文件并保持 600 权限。

6. 启动应用：`sudo appcenter-cli start opmanager`，访问 `http://<NAS IP>:8891/`。

> 修改配置或 `device.env` 后需重启应用：`sudo appcenter-cli stop opmanager && sudo appcenter-cli start opmanager`。管理应用必须使用 `appcenter-cli`（普通用户执行会因 rpcbroker 权限失败，需 sudo）。本地 `cmd/main` 直接执行 start 需要 `TRIM_APPDEST` 等环境变量，不建议手工调用。

## 跨网段访问说明

若 NAS 与路由器 LAN 不在同一网段且无法直达 `192.168.1.1:8898`，可临时在双网卡主机上运行中继：

```sh
python scripts/tcp_relay.py 0.0.0.0 18898 192.168.1.1 8898
```

然后把 NAS 配置中的 `base_url` 改为 `http://<双网卡主机 LAN IP>:18898`。正式部署建议让 NAS 与路由器 LAN 互通后改回 `http://192.168.1.1:8898`。

## NAS 端 API

- `GET /api/health`：应用健康检查（无需登录，仅返回 ok/version/ts）
- `GET /api/auth/status`：登录状态检查（无需登录，返回 configured/authenticated）
- `POST /api/auth/setup`：首次设置管理员密码，body `{password, password_confirm}`（仅未初始化时可调用）
- `POST /api/auth/login` / `POST /api/auth/logout`：登录 / 退出登录，登录成功写入 HttpOnly 会话 Cookie
- `POST /api/auth/password`：修改管理员密码，body `{current_password, new_password, new_password_confirm}`，成功后旧会话全部失效
- 除上述公开认证接口、健康检查及带设备 Token 的 `/api/plugin/traffic-backup` 外，其余 `/api/*` 与 `/reports/*` 均需携带有效登录会话 Cookie；POST/DELETE 需带 `X-Requested-With: QWRTManager` 且同源 `Origin`
- `GET /api/config`：配置摘要（含 `has_token`/`token_env`）
- `GET /api/devices`：设备列表与在线状态
- `GET /api/state?device_id=...`：最新完整状态
- `POST /api/poll`：立即轮询
- `GET /api/network?device_id=...`：读取路由器 WAN/LAN/DHCP/DNS 配置
- `POST /api/actions`：执行动作，body `{device_id, action, params, confirm}`（含新增 `set_wan` / `set_lan`）
- `GET /api/backups`：备份列表
- `GET /api/events`：事件列表
- `GET /api/audit`：审计记录
- `POST /api/devices/<id>/probe`、`POST /api/devices/<id>/connect`：接入探测/连接测试
- `POST /api/devices/<id>/settings`：保存接入配置，body `{username, password, gateway_ip, api_token}`；网关 IP 自动规范化为 `http://<IP>:8898`，密码/Token 留空保持原值
- `POST /api/devices/<id>/install-plugin`：一键通过 SSH 安装/更新路由器插件（自动识别架构和包管理器、不写入 Token、重启并巡检验证）
- `DELETE /api/devices/<id>`：删除已注册设备（从 config.json 移除设备记录并清理 device.env 中对应密码/Token，不修改路由器）
- `POST /api/devices/issue-token`：一键下发 API Token，body `{device_ids?, rotate?}`；默认复用已有 Token，缺失设备共享同一个新 Token，`rotate=true` 为所选设备生成并覆盖为新的共享 Token；优先走插件 HTTP 注册接口，失败回退 SSH 写入并验证
- `POST /api/devices/wifi-batch`：AC 批量下发 2.4G/5G Wi-Fi，body `{device_ids?, profiles:[{band, ssid, encryption, key}]}`；逐设备逐频段调用 `set_wifi` 并返回每个频段结果
- `POST /api/v1/register`：插件注册接口，body `{token}`；默认无 Token 时首次注册可用，已配置 Token 后需带 `X-Agent-Token` 才能轮换
- `POST /api/devices/batch-test`：批量测试已配置路由器与表单 IP，body `{gateway_ip, connection_key}`
- `POST /api/devices/update-plugin-batch`：按更新源仓库获取最新 Release 并批量更新插件，body `{device_ids, repo}`
- `POST /api/settings/update-repo`：保存更新源仓库，body `{repo}`
- `GET /api/packages?device_id=...`：读取指定路由器已安装应用列表；`GET /api/packages?scope=all` 聚合全部设备应用列表（含设备列、架构字段）
- `POST /api/packages/uninstall`：卸载指定设备上的应用，body `{device_id, name}`
- `POST /api/packages/install-batch`：批量下发安装包，body `{device_ids, filename, content_base64}`（支持 `.ipk` / `.apk` / `.opk`，单包上限 32MB）
- `POST /api/reports/weekly`：生成指定设备的每周流量 HTML 报告，body `{device_id}`
- `GET /api/reports`：列出未过期的周报（48 小时自动清理）
- `GET /reports/<filename>`：查看周报 HTML

## 路由端 API

- `GET /api/v1/health`：无鉴权健康检查
- `GET /api/v1/status`：完整状态（`X-Agent-Token`）
- `GET /api/v1/traffic`：流量统计文件与累计流量数据
- `GET /api/v1/backup`：配置备份 tar.gz
- `GET /api/v1/version`：版本信息
- `GET /api/v1/network`：读取 WAN/LAN/DHCP/DNS 配置
- `GET /api/v1/packages`：已安装软件包列表（含架构字段）
- `POST /api/v1/packages/remove`：卸载指定包名应用（body `{name}`，需 `allow_write=1`）
- `POST /api/v1/packages/install`：上传并安装 `.ipk` / `.apk` / `.opk`（原始二进制 body，文件名放在 `X-Package-Filename` 请求头）
- `POST /api/v1/action`：动作，body `{action, params, confirm, dry_run}`；action 取值 `reboot` / `wifi_reload` / `set_wifi` / `wol` / `bind_client` / `unbind_client` / `set_wan` / `set_lan`

## 安全说明

- 路由端 Agent 仅监听局域网，所有查询/动作接口校验令牌；写操作支持 `confirm`/`dry_run`。
- 插件启动时自动维护防火墙 TCP 8898 放行规则（`openwrt-manager-agent-<端口>`），默认放行 `0.0.0.0/0`；可在 LuCI 或 UCI 设置 `firewall_auto=1` 与 `firewall_whitelist`（IP/CIDR 逗号分隔）。配置白名单后防火墙仅放行这些来源，HTTP 接口同时校验来源 IP（本机回环始终允许）。
- NAS 端令牌与密码保存在 `device.env`（600），不进入代码包与前端配置接口（仅返回 `has_token`/`has_password`）；SSH 安装通过 `sshpass -e` 经环境变量传密码，不出现在命令行参数中。
- 访问控制：首次打开 Web 界面设置管理员密码（PBKDF2-HMAC-SHA256 60 万次迭代 + 随机盐，写入数据目录 `auth.json`，权限 0600）；登录后签发 HttpOnly / SameSite=Strict 会话 Cookie（12 小时滑动有效期）。除 `/api/health`、`/api/auth/status`、`/api/auth/setup`、`/api/auth/login`、`/api/auth/logout` 与使用设备专属 Token 的 `/api/plugin/traffic-backup` 外，全部 `/api/*` 接口与 `/reports/*` 报告均需登录会话；写操作额外校验 `X-Requested-With: QWRTManager` 与同源 `Origin`；登录失败 5 次锁定 60 秒；支持修改密码（使旧会话全部失效）与退出登录。
- 标准版常驻服务以 fnOS 专用用户 `opmanager` 运行，不以 root 对外提供 Web/API：安装包内置 `server/edition=package` 标记，`cmd/main` 在 root 拉起时通过 `runuser/su` 降权并在 `spawn_server`/`exec_server` 拒绝 root 启动，Python 启动时再次校验 `euid==0` 立即退出；`install_callback`/`upgrade_callback` 按标记同步重写 `${APPDEST}/config/privilege` 与 `/var/apps/<app>/config/privilege` 两处权限文件并把数据目录归属收敛给 `opmanager`，`upgrade_init` 对历史 root 数据目录提前收敛；root 兼容版使用 `server/edition=root` 与 `run-as: root` 保持 root 运行。
- NAS 端写操作、接入配置保存与插件安装通过审计日志记录并做参数脱敏。
- 被测路由器已按要求卸载 `msd_lite`、`xupnpd`、`p910nd/usb-printer`、`samba` 及其 LuCI 残留，释放 overlay 可写空间（清理前约 6.3M 已用，清理后约 4.2M 已用 / 30.8M 可用）。

## 构建

路由插件（Windows，需 Go 1.24+）：

```powershell
& 'D:\iot\openwrt-manager\router-plugin\scripts\build_pkg.py' --build
```

NAS FPK（在 NAS devpack 目录用 fnpack 1.3.4 签名构建）：

```powershell
# 标准版 x86（专属用户 opmanager 运行，默认）
& 'D:\iot\openwrt-manager\nas-app\packaging\build-staging.ps1'
# 上传 build/opmanager-<ver>-src.tar.gz 到 NAS devpack/opmanager 后：
bash /vol2/@appdata/legado-web/devpack/opmanager/remote-build.sh <ver>

# 标准版 ARM64 管理端：版本按 X.X.9 规则（如管理端 1.8.0 -> ARM 版本 1.8.9），包名 opmanager-arm64，应用名 QWRT管理器-ARM64
& 'D:\iot\openwrt-manager\nas-app\packaging\build-staging.ps1' -Arm64
# 上传 build/opmanager-arm64-<ver>-src-arm64.tar.gz 到 NAS devpack/opmanager-arm64 后解包并用 fnpack 1.3.4 build 签名

# root 兼容版（run-as=root，传 GitHub 仓库 Release）
& 'D:\iot\openwrt-manager\nas-app\packaging\build-staging.ps1' -Root
& 'D:\iot\openwrt-manager\nas-app\packaging\build-staging.ps1' -Root -Arm64
```

## 产物校验

见 `dist/SHA256SUMS`。