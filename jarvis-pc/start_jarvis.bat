@echo off
setlocal
cd /d "%~dp0"

if not exist "data\logs" mkdir "data\logs"
if not exist "data\logs\jarvis.log" type nul > "data\logs\jarvis.log"

start "Jarvis Logs" powershell -NoExit -Command "$Host.UI.RawUI.WindowTitle = 'Jarvis Logs'; Get-Content -Path 'data\logs\jarvis.log' -Wait -Tail 50"

call ".venv\Scripts\activate.bat"

REM Free port 8766 if a stale local_pc_agent/mcp_server instance is still holding it
for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":8766 " ^| findstr "LISTENING" 2^>nul') do (
    taskkill /F /PID %%a >nul 2>&1
)

echo [Jarvis] Starting PC Agent + Raspberry Pi Bridge (0.0.0.0:8766)...

:loop
python local_pc_agent.py %*
if %ERRORLEVEL% EQU 42 (
    echo [Jarvis] Self-upgrade complete. Relaunching...
    goto loop
)

endlocal
