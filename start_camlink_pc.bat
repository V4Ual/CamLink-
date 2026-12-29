@echo off
setlocal
cd /d "%~dp0"

where py >nul 2>&1
if %errorlevel%==0 (
    py python-receiver\desktop_gui.py
    if %errorlevel%==0 goto :done
)

where py >nul 2>&1
if %errorlevel%==0 (
    py python-receiver\desktop_gui.py
    if %errorlevel%==0 goto :done
)

echo.
echo [CamLink] Could not launch Python GUI. Check Python / Pillow / PyAV installation above.
:done
pause
