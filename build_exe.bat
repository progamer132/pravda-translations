@echo off
setlocal EnableExtensions
title Pravda Translations - Build Windows EXE
cd /d "%~dp0"
echo ==========================================================
echo   Building Pravda Translations.exe (--onedir)
echo ==========================================================
echo.
taskkill /F /IM "Pravda Translations.exe" >nul 2>&1
python -m pip show pyinstaller >nul 2>&1
if errorlevel 1 (
    echo Installing PyInstaller...
    python -m pip install pyinstaller
    if errorlevel 1 (
        echo Failed to install PyInstaller.
        if not "%PRAVDA_NO_PAUSE%"=="1" pause
        exit /b 1
    )
)
echo.
python -m PyInstaller --noconfirm --clean "%~dp0Pravda Translations.spec"
if errorlevel 1 (
    echo.
    echo Build failed! Check output above.
    if not "%PRAVDA_NO_PAUSE%"=="1" pause
    exit /b 1
)
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0create_pravda_shortcut.ps1"
echo.
echo Build succeeded! Output: "%~dp0dist\Pravda Translations\Pravda Translations.exe"
echo Keep the entire "%~dp0dist\Pravda Translations" folder together.
if not "%PRAVDA_NO_PAUSE%"=="1" pause
exit /b 0
