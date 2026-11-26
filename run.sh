#!/usr/bin/env bash
# ============================================================
#  云图计划离线服务端 · 启动（Linux / macOS）
# ============================================================
#  启动离线网关 + Web 管理面板（端口取 NC_PANEL_PORT，默认 8090）
#  网关端口见 gateway/state.json，可用 NC_DNS_PORT/NC_GW_PORT/NC_STUB_PORT 覆盖
#  真机前提同上（adb / root / frida-server / 同网 / DNS 指向本机）
# ============================================================
set -e
cd "$(dirname "$0")"

# 定位能跑本项目的 Python（需有 google.protobuf + frida），优先 python3
SYS_PY="$(command -v python3 || true)"
if [ -n "$SYS_PY" ] && "$SYS_PY" -c "import google.protobuf, frida" 2>/dev/null; then
  :
elif [ -n "$(command -v python || true)" ] && "$(command -v python)" -c "import google.protobuf, frida" 2>/dev/null; then
  SYS_PY="$(command -v python)"
else
  SYS_PY=""
fi
if [ -z "$SYS_PY" ] || ! "$SYS_PY" -c "import google.protobuf, frida" 2>/dev/null; then
  echo "[错误] 未找到装有 protobuf + frida 的 Python 3.13。请先运行 ./setup.sh 安装依赖。"
  exit 1
fi
export WB_PY_DIR="$SYS_PY"
echo "[*] 使用 Python: $SYS_PY"

echo "[*] 启动离线网关（DNS + 网关 + stub）..."
"$SYS_PY" gateway/start_offline.py start &

sleep 2

PANEL_PORT="${NC_PANEL_PORT:-8090}"
echo "[*] 启动 Web 管理面板（http://localhost:$PANEL_PORT）..."
"$SYS_PY" tools/ops/web_admin.py --host 0.0.0.0 --port "$PANEL_PORT"
