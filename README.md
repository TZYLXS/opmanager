# QWRT管理器（openwrt-manager）

面向刷了 QWRT/OpenWrt 的路由器与飞牛 fnOS NAS 的本地管理套件：路由器端安装轻量插件（Go Agent + LuCI 页面），NAS 端安装「QWRT管理器」应用（端口 8891），实时采集并展示路由器状态，支持重启、修改 Wi-Fi、Wi-Fi 重载、WoL 唤醒、配置备份，以及从 NAS 管理端一键给 QWRT/OpenWRT 安装或更新路由器插件。

已在以下环境实测通过：

- 路由器：360T7（Qihoo 360T7 / MediaTek MT7981 / 2 核 Cortex-A53），QWRT R25.9.18（OpenWrt 24.10.2，kernel 6.6.106，aarch64）
- NAS：飞牛 fnOS，应用名 `QWRT管理器`，包名 `openwrt-manager`，版本 1.0，端口 8891

## 组成

| 组件 | 路径 | 说明 |
| --- | --- | --- |
| 路由器插件源码 | `router-plugin/agent` | Go 编写的 `openwrt-manager-agent`，监听 `0.0.0.0:8898` |
| 路由器 LuCI 页面 | `router-plugin/openwrt` | 旧版 Lua LuCI 控制器/CBI/视图，菜单「服务 -> QWRT管理器」 |
| 路由器安装包 | `dist/openwrt-manager-agent_1.0_*.ipk/.apk` | arm64/armv7 的 opkg/apk 包，已内置进 NAS FPK 供一键安装 |
| NAS 应用源码 | `nas-app/` | Python 标准库后端 + 原生前端，无第三方依赖（一键安装使用 NAS 自带的 sshpass + ssh） |
| NAS 安装包 | `dist/openwrt-manager_1.0.0_x86_64.fpk` | 已签名 fnOS FPK，约 11.6 MB（内含 arm64/armv7 插件包；清单版本 1.0.0 为 fnpack x.y.z 格式要求，应用内显示 1.0） |
| 跨网段中继 | `scripts/tcp_relay.py` | 仅在 NAS 无法直达路由器 LAN 时临时使用 |

## 已展示指标

- 设备信息：路由器型号、处理器型号、系统版本（固件/OpenWrt/内核/架构）、运行时长、LAN IP/MAC
- 系统资源：CPU 使用率（总体及分核）、可用/已用内存、存储占用、连接数（conntrack/sockstat）
- HNAT：PPE0 / PPE1 使用率与绑定统计
- 网口：每个网口（lan1/lan2/lan3/wan/eth0/br-lan/ra0/rax0）的链路状态、协商速率、双工、MAC/IP、收发字节/包数、错包、实时收发速率
- 流量与终端：WAN 信息（兼容 OpenWrt 24.10 route JSON 的 `nexthop` 网关字段，互联网状态准确）、Wi-Fi（2.4G/5G SSID、信道、加密、客户端数）、在线终端（过滤 WAN 侧 ARP，仅保留 LAN 终端）、每个终端累计下行/上行流量（基于 conntrack 字节增量，持久化到路由器 `/etc/openwrt-manager-traffic.json`）、Mesh 信息
- 自适应界面：宽屏 3 列卡片/双栏面板，窄窗口自动降为 2 列或单列，表格在面板内横向滚动，不出现页面变形
- 菜单拆分：总览 / 网口与流量 / Wi-Fi 与操作 / 终端 / 事件 / 审计 / 备份 / 接入 共 8 个独立菜单
- 事件与审计：后台定时轮询（默认 5 秒）、终端上下线/WAN 断开等事件、写操作/接入配置保存/插件安装审计（参数脱敏）、配置备份记录

## 操作能力

- 重启路由器（需确认）
- 修改 Wi-Fi：band / ssid / channel / enabled / key（需确认）
- Wi-Fi 重载（需确认）
- WoL 网络唤醒（指定 MAC，由路由器发送广播魔术包）
- 配置备份：下载并保存路由器配置 tar.gz 到 NAS 数据目录 `backups/`（需确认）
- 接入配置：在「接入」菜单填写用户名、密码、路由器网关 IP、API Token 并保存；密码/Token 不回显，留空保持原值
- 一键安装/更新路由器插件：使用接入配置里的用户名、密码与网关 IP，通过 SSH（22 端口）自动识别 arm64/armv7 与 opkg/apk，上传应用内置插件包、配置 API Token 与开机自启并重启，随后立即巡检验证；API Token 为空时自动生成并写回 NAS 配置

## 路由器端安装

路由器为 aarch64 时：

```sh
opkg install openwrt-manager-agent_1.0_arm64.ipk
/etc/init.d/openwrt_manager enable
/etc/init.d/openwrt_manager start
```

插件会安装：

- `/usr/bin/openwrt-manager-agent`
- `/etc/init.d/openwrt_manager`
- `/etc/config/openwrt_manager`（含监听地址、令牌、写操作开关）
- LuCI 菜单与页面：服务 -> QWRT管理器

令牌位于 `/etc/config/openwrt_manager` 的 `option token`，API 请求需带请求头 `X-Agent-Token`。`GET /api/v1/health` 无需鉴权。

LuCI 页面可查看运行状态、监听地址、令牌、最近操作与日志；修改令牌后需重启服务。

## NAS 端安装与配置

1. 在 fnOS 应用中心安装 `openwrt-manager_1.0.0_x86_64.fpk`。
2. 访问 `http://<NAS IP>:8891/`，在「接入」菜单填写并保存用户名、密码、路由器网关 IP 与 API Token；密码与 API Token 留空表示保持原值，保存后立即生效并巡检一次。
3. 直接在「接入」菜单点击「一键安装 / 更新路由器插件」即可通过 SSH 安装或更新路由器插件（需路由器开启 SSH，NAS 可访问 22 端口）。插件包已内置在 NAS 应用中，无需手动上传。
4. 也可手工编辑数据目录 `/vol2/@appdata/openwrt-manager/config.json`，设备项示例：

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

5. 手工写入令牌环境变量文件 `/vol2/@appdata/openwrt-manager/device.env`（权限 600）：

```sh
RM_TOKEN_QWRT_360T7='<路由器 /etc/config/openwrt_manager 中的 token>'
```

环境变量命名规则：`RM_TOKEN_<设备ID大写，非字母数字转下划线>`，密码对应 `RM_PASSWORD_<设备ID>`。启动脚本用 `set -a` 自动导出，子进程可读取；通过「接入」菜单保存时会自动原子更新该文件并保持 600 权限。

6. 启动应用：`sudo appcenter-cli start openwrt-manager`，访问 `http://<NAS IP>:8891/`。

> 修改配置或 `device.env` 后需重启应用：`sudo appcenter-cli stop openwrt-manager && sudo appcenter-cli start openwrt-manager`。管理应用必须使用 `appcenter-cli`（普通用户执行会因 rpcbroker 权限失败，需 sudo）。本地 `cmd/main` 直接执行 start 需要 `TRIM_APPDEST` 等环境变量，不建议手工调用。

## 跨网段访问说明

若 NAS 与路由器 LAN 不在同一网段且无法直达 `192.168.1.1:8898`，可临时在双网卡主机上运行中继：

```sh
python scripts/tcp_relay.py 0.0.0.0 18898 192.168.1.1 8898
```

然后把 NAS 配置中的 `base_url` 改为 `http://<双网卡主机 LAN IP>:18898`。正式部署建议让 NAS 与路由器 LAN 互通后改回 `http://192.168.1.1:8898`。

## NAS 端 API

- `GET /api/health`：应用健康检查
- `GET /api/config`：配置摘要（含 `has_token`/`token_env`）
- `GET /api/devices`：设备列表与在线状态
- `GET /api/state?device_id=...`：最新完整状态
- `POST /api/poll`：立即轮询
- `POST /api/actions`：执行动作，body `{device_id, action, params, confirm}`
- `GET /api/backups`：备份列表
- `GET /api/events`：事件列表
- `GET /api/audit`：审计记录
- `POST /api/devices/<id>/probe`、`POST /api/devices/<id>/connect`：接入探测/连接测试
- `POST /api/devices/<id>/settings`：保存接入配置，body `{username, password, gateway_ip, api_token}`；网关 IP 自动规范化为 `http://<IP>:8898`，密码/Token 留空保持原值
- `POST /api/devices/<id>/install-plugin`：一键通过 SSH 安装/更新路由器插件（自动识别架构和包管理器、配置 Token、重启并巡检验证）

## 路由端 API

- `GET /api/v1/health`：无鉴权健康检查
- `GET /api/v1/status`：完整状态（`X-Agent-Token`）
- `GET /api/v1/backup`：配置备份 tar.gz
- `GET /api/v1/version`：版本信息
- `POST /api/v1/action`：动作，body `{action, params, confirm, dry_run}`；action 取值 `reboot` / `wifi_reload` / `set_wifi` / `wol`

## 安全说明

- 路由端 Agent 仅监听局域网，所有查询/动作接口校验令牌；写操作支持 `confirm`/`dry_run`。
- NAS 端令牌与密码保存在 `device.env`（600），不进入代码包与前端配置接口（仅返回 `has_token`/`has_password`）；SSH 安装通过 `sshpass -e` 经环境变量传密码，不出现在命令行参数中。
- NAS 端写操作、接入配置保存与插件安装通过审计日志记录并做参数脱敏。
- 被测路由器已按要求卸载 `msd_lite`、`xupnpd`、`p910nd/usb-printer`、`samba` 及其 LuCI 残留，释放 overlay 可写空间（清理前约 6.3M 已用，清理后约 4.2M 已用 / 30.8M 可用）。

## 构建

路由插件（Windows，需 Go 1.24+）：

```powershell
& 'D:\iot\openwrt-manager\router-plugin\scripts\build_pkg.py' --build
```

NAS FPK（在 NAS devpack 目录用 fnpack 1.3.4 签名构建）：

```powershell
# 本地组装源码包（自动把 router-plugin/dist 中最新 arm64/armv7 ipk/apk 内置到 router-packages）后上传 NAS，远端执行 remote-build.sh
& 'D:\iot\openwrt-manager\nas-app\packaging\build-staging.ps1'
# 上传 build/openwrt-manager-<ver>-src.tar.gz 到 NAS devpack/openwrt-manager 后：
bash /vol2/@appdata/legado-web/devpack/openwrt-manager/remote-build.sh <ver>
```

## 产物校验

见 `dist/SHA256SUMS`。