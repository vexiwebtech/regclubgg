@echo off
rem Opens ClubGG and the coordinate recorder (as admin). Double-click to (re)start.
rem Close any open ClubGG / recorder windows first.
start "" "C:\Users\Public\Desktop\ClubGG.lnk"
echo Waiting for ClubGG to open...
timeout /t 15 /nobreak >nul
powershell -NoProfile -Command "Start-Process cmd.exe -Verb RunAs -ArgumentList '/k cd /d \"%~dp0..\" && title ClubGG Coordinate Recorder (Admin) && .venv\Scripts\python.exe tools\record_coords.py'"
