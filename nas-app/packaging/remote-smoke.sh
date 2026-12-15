#!/bin/bash
# 不经过 fnOS 安装，直接用 NAS 系统 Python 对 FPK 内代码做启动冒烟（临时数据目录，测完即停）。
set -uo pipefail

APP="/vol2/@appdata/legado-web/devpack/openwrt-manager/src/openwrt-manager/app/server"
V="/tmp/om-smoke"
rm -rf "${V}"
mkdir -p "${V}/logs"

cd "${APP}"
RM_DATA_DIR="${V}" RM_LOG_DIR="${V}/logs" RM_HOST=127.0.0.1 RM_PORT=8891 \
  /usr/bin/python3 -m app.main >"${V}/out.log" 2>&1 &
PID=$!

sleep 2.5

echo "== /api/health =="
curl -s --noproxy '*' --max-time 5 http://127.0.0.1:8891/api/health || echo "curl health failed"
echo
echo "== /api/devices =="
curl -s --noproxy '*' --max-time 5 http://127.0.0.1:8891/api/devices | head -c 500 || echo "curl devices failed"
echo
echo "== / (index head) =="
curl -s --noproxy '*' --max-time 5 http://127.0.0.1:8891/ | head -c 120 || echo "curl index failed"
echo

kill "${PID}" 2>/dev/null || true
wait "${PID}" 2>/dev/null || true

echo "== server output tail =="
tail -n 20 "${V}/out.log" 2>/dev/null
