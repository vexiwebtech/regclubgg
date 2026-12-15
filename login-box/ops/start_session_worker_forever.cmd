@echo off
setlocal
cd /d "%~dp0.."
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "ops\watch_worker.ps1" -WorkerScript "session_flow\run_session_worker.py"
