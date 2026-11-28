@echo off
cd /d "%~dp0.."

echo ========================================
echo Starting Stockbit Scraper Application
echo ========================================
echo.
echo Flask server will start on: http://localhost:5151
echo Settings UI available at:   http://localhost:5151/settings
echo Replay UI available at:     http://localhost:5151/replay
echo.
echo Press Ctrl+C to stop the server
echo ========================================
echo.

if exist "venv\Scripts\python.exe" (
    "venv\Scripts\python.exe" app.py
) else (
    python app.py
)

pause
