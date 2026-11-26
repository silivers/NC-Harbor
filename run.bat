@echo off
REM ============================================================
REM  云图计划离线服务端 · 启动（Windows）
REM ============================================================
REM  启动两项（Lua 补丁守护由离线网关顺带自启）：
REM    1) 离线网关（端口见 gateway/state.json，可用 NC_DNS_PORT/NC_GW_PORT/NC_STUB_PORT 覆盖）
REM       → 同时后台拉起 patchd：游戏 pid 变化自动重打十补丁，无需手动 serve patch
REM    2) Web 管理面板（端口取 NC_PANEL_PORT，默认 8090）
REM
REM  真机前提（设备侧）：
REM    - adb 已连且授权；手机已 root
REM    - /data/local/tmp/frida-server 已 push 并 chmod 755
REM    - 游戏已启动（显示层注入需要）
REM    - 手机与电脑同一 Wi-Fi，手机 DNS 指向电脑内网 IP
REM
REM  停止：浏览器面板点「停止服务」，或  任务管理器结束 python 进程
REM ============================================================
cd /d "%~dp0"

REM 面板端口可覆盖，默认 8090（与 web_admin.py 一致）
if not defined NC_PANEL_PORT set "NC_PANEL_PORT=8090"

REM 定位系统 Python（装了 protobuf + frida），避免误用 WorkBuddy 托管 Python
set "SYS_PY="
for /f "delims=" %%i in ('py -c "import sys;print(sys.executable)" 2^>nul') do set "SYS_PY=%%i"
if not defined SYS_PY set "SYS_PY=python"
echo [*] 使用 Python: %SYS_PY%
set "WB_PY_DIR=%SYS_PY%"

echo [*] 启动离线网关（DNS + 网关 + stub）...
start "nc-offline-gateway" /min "%SYS_PY%" gateway/start_offline.py start

timeout /t 2 >nul

echo [*] 启动 Web 管理面板（http://localhost:%NC_PANEL_PORT%）...
start "nc-web-admin" /min "%SYS_PY%" tools/ops/web_admin.py --host 0.0.0.0 --port %NC_PANEL_PORT%

echo.
echo [已启动] Web 管理面板：http://localhost:%NC_PANEL_PORT%
echo [提示]   手机浏览器访问 http://^<电脑内网IP^>:%NC_PANEL_PORT% 可做同屏管理
echo [停止]   面板点「停止服务」，或 taskkill /f /im python.exe
echo.
pause
