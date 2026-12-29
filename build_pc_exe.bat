@echo off
setlocal
cd /d "%~dp0"

echo [1/4] Checking Virtual Camera DLL...
if not exist "virtual-cam\build\camlink_vcam.dll" (
    if exist "virtual-cam\build_vcam.ps1" (
        powershell -NoProfile -ExecutionPolicy Bypass -File "virtual-cam\build_vcam.ps1"
        if %errorlevel% neq 0 goto :error
    ) else if exist "%LOCALAPPDATA%\CamLink\camlink_vcam.dll" (
        echo Using registered camlink_vcam.dll from %LOCALAPPDATA%\CamLink\
    ) else (
        echo [Warning] camlink_vcam.dll not found; building without bundled DLL.
    )
)

echo [2/4] Installing dependencies + PyInstaller via py...
set "PY_CMD=py"
where py >nul 2>&1
if %errorlevel% neq 0 set "PY_CMD=py -3"

%PY_CMD% -m pip install -r python-receiver\requirements.txt pyinstaller
if %errorlevel% neq 0 goto :error

echo [3/4] Building standalone CamLink.exe...
%PY_CMD% -m PyInstaller --clean --noconfirm installer\camlink.spec
if %errorlevel% neq 0 goto :error

echo [4/4] Building Windows Setup Installer (dist\CamLinkSetup.exe)...
%PY_CMD% -m PyInstaller --clean --noconfirm installer\camlink_setup.spec
if %errorlevel% neq 0 goto :error

echo.
echo Build finished! Outputs:
if exist "dist\CamLink.exe" echo   - dist\CamLink.exe        (portable app)
if exist "dist\CamLinkSetup.exe" echo   - dist\CamLinkSetup.exe   (Windows installer wizard)
if /i not "%~1"=="--no-pause" pause
exit /b 0

:error
echo.
echo [CamLink] Build failed. See errors above.
if /i not "%~1"=="--no-pause" pause
exit /b 1
