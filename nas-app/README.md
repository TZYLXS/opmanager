# QWRT管理器 NAS 端（opmanager）

飞牛 fnOS 应用「QWRT管理器」的源码目录，包名 `opmanager`，默认监听端口 `8891`。完整项目说明、安装配置与协议见上级目录 `README.md`。

## 运行用户与版本

- **标准版**（`build-staging.ps1`，默认）：`packaging/fnos/config/privilege` 为 `run-as: package`，指定 `username/groupname: opmanager`；常驻 Python 服务以 fnOS 专用用户 `opmanager` 运行。`cmd/main` 若被 root 拉起，会先 `chown -R opmanager:opmanager` 数据目录，再通过 `runuser/su` 降权启动；也可由 fnOS 直接以 `opmanager` 启动。
- **root 兼容版**（`build-staging.ps1 -Root`）：仅把 FPK 内的 `config/privilege` 改为 `run-as: root`，其余源码一致，包文件名带 `-root`；用于 GitHub 仓库 Release 与旧环境兼容。
- 升级/安装回调（`install_callback`、`upgrade_callback`、`upgrade_init`）会在 root 阶段把历史数据目录 `/vol2/@appdata/opmanager` 的属主收敛给 `opmanager`，并将 `device.env` 收紧为 600。标准版下 `device.env` 由降权后的进程读取，不进入 root 阶段环境。

## 本地运行

要求 Python 3.10+，无第三方依赖。

```powershell
cd D:\iot\openwrt-manager\nas-app
python -m app.main
```

默认读取当前目录的 `config.json`（可从 `config.example.json` 复制），环境变量：

- `RM_HOST`：监听地址（fnOS 启动脚本默认 `0.0.0.0`）
- `RM_PORT`：监听端口（默认 `8891`）
- `RM_DATA_DIR`：数据目录（配置、日志、状态、事件、审计、备份），fnOS 下为 `/vol2/@appdata/opmanager`
- `RM_TOKEN_<设备ID>`：路由器插件令牌，命名规则见上级 README

## 目录

- `app/`：后端（`main.py`、`config.py`、`adapters/openwrt.py` 等）
- `app/assets/ieee_oui.tsv.gz`：内置 IEEE 官方 OUI 厂商库（MA-L/MA-M/MA-S/IAB），离线查询
- `app/identify.py`：终端识别，主机名前缀规则优先（如 `trim*` → 飞牛 fnOS），MAC OUI 厂商库兜底
- `app/bridge.py`：Bridge 菊花链发现（同 Token 插件节点递归扫描，同网段自动去重）与 NAS 自动注册
- `scripts/update_oui.py`：从 IEEE 官方注册表更新内置 OUI 库
- `scripts/test_bridge.py`、`scripts/test_bridge_register.py`：Bridge 发现与注册逻辑本地测试
- `web/`：前端页面（总览、网口与流量、Wi-Fi 与操作、终端、事件、审计/备份/接入探测）
- `packaging/fnos/`：fnOS 应用清单、启动脚本 `cmd/main`、图标配置等
- `packaging/build-staging.ps1`：组装源码包
- `packaging/remote-build.sh`：NAS 上用 fnpack 1.3.4 签名构建 FPK
- `packaging/verify-fpk.py`：校验签名与禁入项
- `config.example.json`：配置示例

## 安装说明

在 NAS 上：`sudo appcenter-cli install-fpk /tmp/opmanager.fpk`。若已安装同版本，安装器会判定已安装而不替换文件；升级需提高版本后重装，或先 `sudo appcenter-cli uninstall opmanager` 再全新安装（数据目录 `/vol2/@appdata/opmanager` 会保留）。

启动应用后检查：

```sh
curl -s http://127.0.0.1:8891/api/health
curl -s http://127.0.0.1:8891/api/devices
curl -s 'http://127.0.0.1:8891/api/state?device_id=qwrt-360t7'
```

`/api/devices` 中应显示 `has_token: true` 且 `last_status: "online"`。

## 更新内置 OUI 厂商库

```powershell
cd D:\iot\openwrt-manager\nas-app
python scripts\update_oui.py
```

脚本会从 `standards-oui.ieee.org` 下载官方 CSV 并重建 `app/assets/ieee_oui.tsv.gz`。终端数据中会附带 `vendor`、`vendor_display`、`mac_randomized` 字段；随机/本地管理 MAC 不查询厂商，单独标注“随机 MAC”。