@echo off
setlocal
cd /d "%~dp0.."
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "ops\watch_worker.ps1" -WorkerScript "registration_flow\run_registration_worker.py"
