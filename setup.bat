@echo off
title Pravda Translations - setup
cd /d "%~dp0"
echo ==========================================================
echo   Pravda Translations - one-time setup
echo   1) installs the Python packages from requirements.txt
echo   2) creates Pravda Translations.lnk (if EXE is built)
echo ==========================================================
echo.
python -m pip install -r requirements.txt
if errorlevel 1 (
    echo.
    echo Installation failed. Install Python 3.10+ from python.org,
    echo tick "Add python.exe to PATH", then run setup.bat again.
    pause
    exit /b 1
)
echo.
if exist "%~dp0dist\Pravda Translations\Pravda Translations.exe" (
    powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0create_pravda_shortcut.ps1"
)
echo.
echo Setup finished. Run "Pravda Translations" from your Desktop or run.bat.
pause
