@echo off
REM ============================================================
REM  Headless launcher (for Task Scheduler / CI, no pause)
REM ------------------------------------------------------------
REM  Difference vs run.bat: run.bat ends with `pause` and is meant
REM  for manual double-click. This one starts the three services,
REM  then blocks on the web panel so the whole process tree stays
REM  attached to a stable host instead of an agent session job.
REM  Stop: panel button "stop services", or taskkill /f /im python.exe
REM ============================================================
cd /d "%~dp0"

REM 面板端口可覆盖，默认 8090（与 web_admin.py 一致）
if not defined NC_PANEL_PORT set "NC_PANEL_PORT=8090"

set "PY="
for /f "delims=" %%i in ('py -c "import sys;print(sys.executable)" 2^>nul') do set "PY=%%i"
if not defined PY set "PY=python"

echo [*] Python: %PY%
echo [*] starting three services...
"%PY%" gateway\start_offline.py start

echo [*] web panel on :%NC_PANEL_PORT% (this window stays open)...
"%PY%" tools\ops\web_admin.py --host 127.0.0.1 --port %NC_PANEL_PORT%
