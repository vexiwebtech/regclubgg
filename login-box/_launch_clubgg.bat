@echo off
set "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS=--remote-debugging-port=9222 --remote-allow-origins=* --disable-features=msSmartScreenProtection --proxy-server=http://127.0.0.1:8090"
set "WEBVIEW2_USER_DATA_FOLDER=C:\Users\Bot1\Downloads\clubgg-bot-cdp\clubgg-bot-cdp\webview2_data"
start "" "C:\Program Files\ClubGG\ClubGG.exe"
