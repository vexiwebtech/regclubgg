@echo off
echo ============================================
echo   ClubGG Bot — Windows Setup
echo ============================================
echo.

:: Check Python
python --version >nul 2>&1
if %errorlevel% neq 0 (
    echo [ERROR] Python not found! Install Python 3.10+ from python.org
    echo         Make sure to check "Add Python to PATH" during install.
    pause
    exit /b 1
)

echo [OK] Python found
python --version
echo.

:: Install dependencies
echo Installing dependencies...
pip install -r requirements.txt
if %errorlevel% neq 0 (
    echo [ERROR] Failed to install dependencies
    pause
    exit /b 1
)
echo [OK] Dependencies installed
echo.

:: Create screenshots folder
if not exist screenshots (
    mkdir screenshots
    echo [OK] Created screenshots folder
) else (
    echo [OK] Screenshots folder exists
)

:: Check .env
if not exist .env (
    copy .env.example .env
    echo [OK] Created .env from .env.example
    echo [!]  Edit .env with your API keys and ClubGG path
) else (
    echo [OK] .env file exists
)

echo.
echo ============================================
echo   Setup complete! Next steps:
echo ============================================
echo.
echo   1. Edit .env with your settings
echo   2. Open ClubGG on this machine
echo   3. Run: python capture_screenshots.py
echo      (captures the UI buttons for the bot)
echo   4. Run: python verify_screenshots.py
echo      (checks if screenshots match)
echo   5. Run: python clubgg_bot.py
echo      (starts the bot!)
echo.
pause
