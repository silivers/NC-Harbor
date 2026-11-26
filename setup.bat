@echo off
REM ============================================================
REM  云图计划离线服务端 · 真机环境一键部署（Windows）
REM ============================================================
REM  本脚本把依赖直接装进「系统 Python」，不创建任何虚拟环境。
REM  （若你坚持隔离，可先  python -m venv .venv  然后  .venv\Scripts\activate
REM    再运行本脚本——但默认推荐直接用系统 Python，简单可靠。）
REM ============================================================
cd /d "%~dp0"

REM 定位系统 Python（优先用 py 启动器，避开 WorkBuddy 托管 Python）
set "SYS_PY="
for /f "delims=" %%i in ('py -c "import sys;print(sys.executable)" 2^>nul') do set "SYS_PY=%%i"
if not defined SYS_PY set "SYS_PY=python"

echo [*] 检测到 Python: %SYS_PY%
"%SYS_PY%" --version >nul 2>&1 || (
    echo [错误] 未检测到 Python。请先到 https://www.python.org 安装 3.13 并勾选 "Add to PATH"。
    pause
    exit /b 1
)

echo [*] 升级 pip ...
"%SYS_PY%" -m pip install --upgrade pip

echo [*] 安装运行时依赖（protobuf / cryptography / frida / frida-tools）...
"%SYS_PY%" -m pip install -r "%~dp0requirements.txt"

echo [*] 生成本地网关证书（CA + 服务器证书，首次安装强制签发）...
"%SYS_PY%" "%~dp0gateway\gen_certs.py" --force || (
    echo [错误] 证书生成失败，请检查 cryptography 是否安装成功。
    pause
    exit /b 1
)

echo.
echo [完成] 依赖已安装到 %SYS_PY%，网关证书已生成。
echo [提示] 首次启动会向设备强制重装本次生成的 CA。
echo [下一步] 运行  run.bat  启动离线服务 + Web 管理面板。
echo.
pause
