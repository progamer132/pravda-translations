@echo off
title Pravda Translations
echo ==========================================================
echo   Pravda Translations
echo   Live speech translation for Windows
echo ==========================================================
echo.
echo Launching Pravda Translations...
python app.py
if errorlevel 1 (
    echo.
    echo Something went wrong. Press any key to inspect errors...
    pause
)
