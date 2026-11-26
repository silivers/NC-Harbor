#!/usr/bin/env bash
# ============================================================
#  云图计划离线服务端 · 真机环境一键部署（Linux / macOS）
# ============================================================
#  本脚本把依赖直接装进「系统 Python」，不创建虚拟环境。
# ============================================================
set -e

# 定位 Python（需 3.13；优先 python3）
if command -v python3 >/dev/null 2>&1; then
  SYS_PY="$(command -v python3)"
elif command -v python >/dev/null 2>&1; then
  SYS_PY="$(command -v python)"
else
  echo "[错误] 未检测到 Python。请先安装 Python 3.13。"
  exit 1
fi

echo "[*] 检测到 Python: $SYS_PY"
"$SYS_PY" --version

echo "[*] 升级 pip ..."
"$SYS_PY" -m pip install --upgrade pip

echo "[*] 安装运行时依赖（protobuf / cryptography / frida / frida-tools）..."
"$SYS_PY" -m pip install -r "$(dirname "$0")/requirements.txt"

echo "[*] 生成本地网关证书（CA + 服务器证书，首次安装强制签发）..."
"$SYS_PY" "$(dirname "$0")/gateway/gen_certs.py" --force

echo
echo "[完成] 依赖已安装到 $SYS_PY，网关证书已生成。"
echo "[提示] 首次启动会向设备强制重装本次生成的 CA。"
echo "[下一步] 运行  ./run.sh  启动离线服务 + Web 管理面板。"
