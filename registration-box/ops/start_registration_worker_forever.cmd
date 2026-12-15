@echo off
setlocal
cd /d "%~dp0.."
rem Minimize this console so it never occludes ClubGG (breaks the bot's capture + live view).
powershell.exe -NoProfile -ExecutionPolicy Bypass -File ".\ops\minimize_console.ps1"
rem Keep console windows minimized CONTINUOUSLY (they can reappear) so nothing ever covers ClubGG.
start "KeepConsoleMin" /min powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File ".\ops\keep_console_minimized.ps1"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File ".\ops\watch_worker.ps1" -WorkerType registration
