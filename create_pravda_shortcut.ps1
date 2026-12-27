# Creates Pravda Translations.lnk next to the project (and on Desktop)
# pointing directly to dist\Pravda Translations\Pravda Translations.exe.

$appDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$exePath = Join-Path $appDir "dist\Pravda Translations\Pravda Translations.exe"
$icoPath = Join-Path $appDir "assets\pravda.ico"
if (-not (Test-Path $exePath)) {
    Write-Host "EXE not found at $exePath. Run build_exe.bat first." -ForegroundColor Red
    exit 1
}

$shell = New-Object -ComObject WScript.Shell
foreach ($targetDir in @($appDir, [Environment]::GetFolderPath("Desktop"))) {
    $lnkPath = Join-Path $targetDir "Pravda Translations.lnk"
    $lnk = $shell.CreateShortcut($lnkPath)
    $lnk.TargetPath = $exePath
    $lnk.WorkingDirectory = Split-Path -Parent $exePath
    $lnk.IconLocation = $(if (Test-Path $icoPath) { "$icoPath,0" } else { "$exePath,0" })
    $lnk.Description = "Pravda Translations - live speech translation"
    $lnk.Save()
    Write-Host "Shortcut created: $lnkPath" -ForegroundColor Green
}
