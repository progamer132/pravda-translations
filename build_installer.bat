@echo off
setlocal EnableExtensions EnableDelayedExpansion
title Pravda Translations - Build Installer
cd /d "%~dp0"

set "NO_PAUSE="
set "SKIP_EXE="
for %%A in (%*) do (
    if /I "%%~A"=="--no-pause" set "NO_PAUSE=1"
    if /I "%%~A"=="--skip-exe" set "SKIP_EXE=1"
)

set "DIST_DIR=%~dp0dist\Pravda Translations"
set "ISS_FILE=%~dp0installer\PravdaTranslations.iss"
set "OUTPUT_DIR=%~dp0installer\output"
set "SETUP_EXE=%OUTPUT_DIR%\Pravda-Translations-Setup.exe"
set "README_SRC=%~dp0installer\README.txt"
set "SHARE_DIR=%~dp0..\pravda translation install"

echo ==========================================================
echo   Pravda Translations - Build EXE + Setup Installer
echo ==========================================================
echo.

if not defined SKIP_EXE (
    set "BEFORE_MB=N/A"
    if exist "%DIST_DIR%" (
        for /f "usebackq delims=" %%S in (`powershell -NoProfile -Command "$s=(Get-ChildItem -LiteralPath '%DIST_DIR%' -Recurse -File -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum; if ($null -eq $s) { '0.00 MB' } else { '{0:N2} MB' -f ($s/1MB) }"`) do set "BEFORE_MB=%%S"
    )
    echo Dist size before build: !BEFORE_MB!
    echo.

    set "PRAVDA_NO_PAUSE=1"
    call "%~dp0build_exe.bat"
    set "BUILD_RC=!ERRORLEVEL!"
    set "PRAVDA_NO_PAUSE="
    if not "!BUILD_RC!"=="0" (
        echo.
        echo EXE build failed. Aborting installer build.
        if not defined NO_PAUSE pause
        exit /b 1
    )
) else (
    if not exist "%DIST_DIR%\Pravda Translations.exe" (
        echo ERROR: "%DIST_DIR%\Pravda Translations.exe" not found. Run without --skip-exe.
        if not defined NO_PAUSE pause
        exit /b 1
    )
    echo Skipping PyInstaller EXE rebuild ^(--skip-exe^).
)

set "AFTER_MB=N/A"
if exist "%DIST_DIR%" (
    for /f "usebackq delims=" %%S in (`powershell -NoProfile -Command "$s=(Get-ChildItem -LiteralPath '%DIST_DIR%' -Recurse -File -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum; if ($null -eq $s) { '0.00 MB' } else { '{0:N2} MB' -f ($s/1MB) }"`) do set "AFTER_MB=%%S"
)
echo.
if defined BEFORE_MB echo Dist size before build: !BEFORE_MB!
echo Dist size : !AFTER_MB!
echo.

set "ISCC="
for %%P in (
    "%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"
    "C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
    "%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
    "%ProgramFiles%\Inno Setup 6\ISCC.exe"
) do (
    if not defined ISCC if exist "%%~P" set "ISCC=%%~P"
)
if not defined ISCC (
    for /f "delims=" %%I in ('where ISCC.exe 2^>nul') do (
        if not defined ISCC set "ISCC=%%I"
    )
)

if not defined ISCC (
    echo Inno Setup 6 ^(ISCC.exe^) was not found on this PC.
    echo Download and install it from: https://jrsoftware.org/isdl.php
    echo Then re-run "%~nx0" to build Pravda-Translations-Setup.exe.
    if not defined NO_PAUSE pause
    exit /b 2
)

if exist "%OUTPUT_DIR%\*.bin" del /F /Q "%OUTPUT_DIR%\*.bin" >nul 2>&1
if exist "%SETUP_EXE%" del /F /Q "%SETUP_EXE%" >nul 2>&1

echo Compiling installer with: "!ISCC!"
"!ISCC!" "%ISS_FILE%"
if errorlevel 1 (
    echo.
    echo Installer compilation failed.
    if not defined NO_PAUSE pause
    exit /b 1
)

if not exist "%SETUP_EXE%" (
    echo.
    echo ERROR: Expected installer not found at "%SETUP_EXE%".
    if not defined NO_PAUSE pause
    exit /b 1
)

if exist "%OUTPUT_DIR%\*.bin" (
    echo.
    echo ERROR: Split .bin files were generated in "%OUTPUT_DIR%". Expected a single self-contained EXE.
    dir /B "%OUTPUT_DIR%\*.bin"
    if not defined NO_PAUSE pause
    exit /b 1
)

if not exist "%README_SRC%" (
    echo.
    echo ERROR: README.txt missing at "%README_SRC%".
    if not defined NO_PAUSE pause
    exit /b 1
)

echo.
echo Preparing share folder: "%SHARE_DIR%"
powershell -NoProfile -Command "$d = [IO.Path]::GetFullPath('%SHARE_DIR%'); if (Test-Path -LiteralPath $d) { Get-ChildItem -LiteralPath $d -Force | Remove-Item -Recurse -Force } else { New-Item -ItemType Directory -Path $d -Force | Out-Null }; Copy-Item -LiteralPath '%SETUP_EXE%' -Destination (Join-Path $d 'Pravda-Translations-Setup.exe') -Force; Copy-Item -LiteralPath '%README_SRC%' -Destination (Join-Path $d 'README.txt') -Force"
if errorlevel 1 (
    echo ERROR: Failed to populate "%SHARE_DIR%".
    if not defined NO_PAUSE pause
    exit /b 1
)

set "INSTALLER_MB=N/A"
for /f "usebackq delims=" %%S in (`powershell -NoProfile -Command "$s=(Get-Item -LiteralPath '%SETUP_EXE%').Length; '{0:N2} MB' -f ($s/1MB)"`) do set "INSTALLER_MB=%%S"

echo.
echo ==========================================================
echo   Installer ready : "%SETUP_EXE%"
echo   Installer size  : !INSTALLER_MB!
echo   Share folder    : "%SHARE_DIR%"
echo   Folder contents :
dir /B "%SHARE_DIR%"
echo ==========================================================
if not defined NO_PAUSE pause
exit /b 0
