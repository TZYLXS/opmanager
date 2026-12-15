# QWRT管理器 NAS 端（openwrt-manager）

飞牛 fnOS 应用「QWRT管理器」的源码目录，包名 `openwrt-manager`，默认监听端口 `8891`。完整项目说明、安装配置与协议见上级目录 `README.md`。

## 本地运行

要求 Python 3.10+，无第三方依赖。

```powershell
cd D:\iot\openwrt-manager\nas-app
python -m app.main
```

默认读取当前目录的 `config.json`（可从 `config.example.json` 复制），环境变量：

- `RM_HOST`：监听地址（fnOS 启动脚本默认 `0.0.0.0`）
- `RM_PORT`：监听端口（默认 `8891`）
- `RM_DATA_DIR`：数据目录（配置、日志、状态、事件、审计、备份），fnOS 下为 `/vol2/@appdata/openwrt-manager`
- `RM_TOKEN_<设备ID>`：路由器插件令牌，命名规则见上级 README

## 目录

- `app/`：后端（`main.py`、`config.py`、`adapters/openwrt.py` 等）
- `web/`：前端页面（总览、网口与流量、Wi-Fi 与操作、终端、事件、审计/备份/接入探测）
- `packaging/fnos/`：fnOS 应用清单、启动脚本 `cmd/main`、图标配置等
- `packaging/build-staging.ps1`：组装源码包
- `packaging/remote-build.sh`：NAS 上用 fnpack 1.3.4 签名构建 FPK
- `packaging/verify-fpk.py`：校验签名与禁入项
- `config.example.json`：配置示例

## 安装说明

在 NAS 上：`sudo appcenter-cli install-fpk /tmp/openwrt-manager.fpk`。若已安装同版本，安装器会判定已安装而不替换文件；升级需提高版本后重装，或先 `sudo appcenter-cli uninstall openwrt-manager` 再全新安装（数据目录 `/vol2/@appdata/openwrt-manager` 会保留）。

启动应用后检查：

```sh
curl -s http://127.0.0.1:8891/api/health
curl -s http://127.0.0.1:8891/api/devices
curl -s 'http://127.0.0.1:8891/api/state?device_id=qwrt-360t7'
```

`/api/devices` 中应显示 `has_token: true` 且 `last_status: "online"`。