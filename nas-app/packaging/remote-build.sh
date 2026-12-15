#!/bin/bash
# 在 NAS 上解包并使用 fnpack 1.3.4 构建已签名 FPK。
# 由本机通过 nas.py 调用：bash remote-build.sh <version>
set -euo pipefail

VER="${1:-0.1.0}"
BASE="/vol2/@appdata/legado-web/devpack"
PKGROOT="${BASE}/openwrt-manager"
TAR="${PKGROOT}/openwrt-manager-${VER}-src.tar.gz"
FN="${BASE}/fnpack-1.3.4"
export HOME="${BASE}"

echo "== [1/6] 检查输入 =="
ls -l "${TAR}"
"${FN}" version 2>/dev/null || { "${FN}" --help 2>/dev/null | head -3 || true; }

echo "== [2/6] 解包 =="
cd "${PKGROOT}"
rm -rf src
mkdir -p src
tar xzf "${TAR}" -C src
APP="${PKGROOT}/src/openwrt-manager"
[ -f "${APP}/manifest" ] || { echo "manifest 缺失: ${APP}"; exit 1; }
chmod +x "${APP}"/cmd/*

echo "== [3/6] NAS Python 语法检查 =="
/usr/bin/python3 -m py_compile \
  "${APP}/app/server/app/"*.py \
  "${APP}/app/server/app/adapters/"*.py
echo "py_compile OK"

echo "== [4/6] 证书状态 =="
"${FN}" cert status | sed -n '1,20p'

echo "== [5/6] fnpack build =="
cd "${APP}"
rm -f ./*.fpk
"${FN}" build

echo "== [6/6] 产物 =="
ls -la "${APP}"/*.fpk
for f in "${APP}"/*.fpk; do
  [ -e "$f" ] || continue
  echo "--- META-INF in $(basename "$f") ---"
  tar tzf "$f" | grep -E 'META-INF/(checksums.json|developer.crt|signature.json)' || echo "WARN: 未找到签名元数据"
  sha256sum "$f"
done
