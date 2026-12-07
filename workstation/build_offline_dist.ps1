$ErrorActionPreference = "Stop"

$RootDir = Split-Path -Parent $PSScriptRoot
$VenvPython = Join-Path $RootDir ".venv\Scripts\python.exe"
$WorkDir = Join-Path $RootDir "workstation"
$DistDir = Join-Path $RootDir "dist"
$BuildDir = Join-Path $RootDir "build"

if (-not (Test-Path $VenvPython)) {
    throw "Virtualenv python not found at $VenvPython"
}

Set-Location $RootDir

& $VenvPython -m PyInstaller `
    --noconfirm `
    --clean `
    --onedir `
    --noconsole `
    --name "MammoSoon" `
    --icon "$WorkDir\mammo_soon.ico" `
    --distpath $DistDir `
    --workpath $BuildDir `
    --specpath $BuildDir `
    --paths $RootDir `
    --collect-all rapidocr_onnxruntime `
    --collect-binaries onnxruntime `
    --hidden-import pystray._win32 `
    --hidden-import pynput.keyboard._win32 `
    --hidden-import pynput.mouse._win32 `
    --exclude-module PySide6.QtWebEngineCore `
    --exclude-module PySide6.QtWebEngineWidgets `
    --exclude-module PySide6.QtQml `
    --exclude-module PySide6.QtQuick `
    --exclude-module PySide6.QtSql `
    --exclude-module PySide6.QtNetwork `
    --exclude-module PySide6.QtMultimedia `
    --exclude-module PySide6.QtOpenGL `
    --exclude-module PySide6.QtPdf `
    --exclude-module PySide6.QtPrintSupport `
    --exclude-module PySide6.QtTest `
    --exclude-module PySide6.QtXml `
    --exclude-module PySide6.Qt3DCore `
    --exclude-module PySide6.QtCharts `
    --exclude-module PySide6.QtSvg `
    --exclude-module webview `
    --exclude-module pythonnet `
    --exclude-module tkinter `
    (Join-Path $WorkDir "main.py")

if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}

$OutExe = Join-Path $DistDir "MammoSoon\MammoSoon.exe"
$SelftestOut = Join-Path $DistDir "MammoSoon\selftest_result.txt"
if (Test-Path $SelftestOut) { Remove-Item $SelftestOut -Force }

$proc = Start-Process -FilePath $OutExe -ArgumentList "--selftest", "--selftest-out", "`"$SelftestOut`"" -Wait -PassThru
if ($proc.ExitCode -ne 0) {
    if (Test-Path $SelftestOut) { Get-Content $SelftestOut }
    Write-Error "Packaged exe selftest failed with exit code $($proc.ExitCode)"
    exit $proc.ExitCode
}

Get-Content $SelftestOut
Write-Output "Build & selftest succeeded: $OutExe"
