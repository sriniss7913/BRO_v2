@echo off
setlocal
cd /d "G:\BRO-V2\jarvis-pc"

if not exist "data\logs" mkdir "data\logs"
if not exist "data\logs\jarvis.log" type nul > "data\logs\jarvis.log"

REM Free port 8766 if a stale instance is holding it
for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":8766 " ^| findstr "LISTENING" 2^>nul') do (
    taskkill /F /PID %%a >nul 2>&1
)

:loop
"G:\BRO-V2\jarvis-pc\.venv\Scripts\python.exe" local_pc_agent.py --daemon >> "data\logs\jarvis_stdout.log" 2>&1
if %ERRORLEVEL% EQU 42 (
    timeout /t 2 /nobreak >nul
    goto loop
)
timeout /t 5 /nobreak >nul
goto loop
