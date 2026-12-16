param(
    [switch]$SkipPyInstaller,
    [switch]$RebuildJava,
    [string]$DistDir,
    [string]$BridgeVersionFile,
    [string]$SetupVersionFile
)

$ErrorActionPreference = 'Stop'
$RightPcDir = $PSScriptRoot
$RootDir = Split-Path -Parent $RightPcDir
$VenvPython = Join-Path $RootDir '.venv\Scripts\python.exe'
if (-not $DistDir) { $DistDir = Join-Path $RootDir 'dist' }
$BridgeVersionArgs = @()
if ($BridgeVersionFile) { $BridgeVersionArgs = @('--version-file', $BridgeVersionFile) }
$SetupVersionArgs = @()
if ($SetupVersionFile) { $SetupVersionArgs = @('--version-file', $SetupVersionFile) }
$BuildDir = Join-Path $RootDir 'build\right_pc_installer'
$PyWorkDir = Join-Path $BuildDir 'pyinstaller_work'
$PySpecDir = Join-Path $BuildDir 'spec'

if (-not (Test-Path -LiteralPath $VenvPython)) {
    throw "Virtualenv python not found at $VenvPython"
}

New-Item -ItemType Directory -Path $DistDir -Force | Out-Null
New-Item -ItemType Directory -Path $BuildDir -Force | Out-Null

# 1. Ensure RisBridgeAgent.jar (Java 1.4.2 bridge) is built
$JarPath = Join-Path $RightPcDir 'ris_bridge\dist\RisBridgeAgent.jar'
if ($RebuildJava -or -not (Test-Path -LiteralPath $JarPath)) {
    Write-Host "[1/4] Building RisBridgeAgent.jar..."
    & (Join-Path $RightPcDir 'ris_bridge\Build-RisBridge.ps1')
} else {
    Write-Host "[1/4] Using existing RisBridgeAgent.jar ($((Get-Item $JarPath).Length) bytes)"
}
if (-not (Test-Path -LiteralPath $JarPath)) {
    throw "Expected Java bridge missing: $JarPath"
}

# 2. Bundle MammoRisBridge.exe via PyInstaller
$BridgeExe = Join-Path $DistDir 'MammoRisBridge.exe'
$IcoPath = Join-Path $RootDir 'workstation\mammo_soon.ico'
$SelectorsPath = Join-Path $RightPcDir 'ris_bridge\ris_selectors.json'
$BridgeEntryPy = Join-Path $RightPcDir 'bridge\mammo_bridge_server.py'

if (-not $SkipPyInstaller -or -not (Test-Path -LiteralPath $BridgeExe)) {
    & $VenvPython -c 'import xlrd'
    if ($LASTEXITCODE -ne 0) { throw 'Please install xlrd in the build environment.' }
    & (Join-Path $RootDir 'tools\ris-probe\Build-Batch.ps1')
    Write-Host "[2/4] Bundling MammoRisBridge.exe with PyInstaller..."
    & $VenvPython -m PyInstaller `
        --noconfirm `
        --clean `
        --onefile `
        --noconsole `
        --name MammoRisBridge `
        --icon "$IcoPath" `
        @BridgeVersionArgs `
        --distpath "$DistDir" `
        --workpath "$PyWorkDir" `
        --specpath "$PySpecDir" `
        --paths "$RightPcDir" `
        --paths (Join-Path $RootDir 'tools\ris-probe') `
        --add-binary "$(Join-Path $RootDir 'build\ris-probe\PacsBatch.exe');." `
        --add-data "$(Join-Path $RootDir 'build\ris-probe\StudySummary.ps1');." `
        --hidden-import bridge.mammo_ris_inject `
        --hidden-import bridge.ris_bridge_setup `
        --add-data "$JarPath;ris_bridge" `
        --add-data "$SelectorsPath;." `
        --add-data "$IcoPath;assets" `
        --exclude-module PySide6 `
        --exclude-module rapidocr_onnxruntime `
        --exclude-module onnxruntime `
        "$BridgeEntryPy"

    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller failed for MammoRisBridge.exe (exit $LASTEXITCODE)"
    }
}
if (-not (Test-Path -LiteralPath $BridgeExe)) {
    throw "Expected output missing: $BridgeExe"
}
Write-Host "[OK] Built $BridgeExe ($((Get-Item $BridgeExe).Length) bytes)"

# 3. Bundle MammoSoon-RightPC-Setup.exe via PyInstaller (contains MammoRisBridge.exe + RisBridgeAgent.jar + chrome-extension/)
Write-Host "[3/4] Bundling MammoSoon-RightPC-Setup.exe with PyInstaller..."
$ExtDir = Join-Path $RightPcDir 'chrome-extension'
$InstallerPy = Join-Path $RightPcDir 'installer\installer.py'
$SetupExe = Join-Path $DistDir 'MammoSoon-RightPC-Setup.exe'

& $VenvPython -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --noconsole `
    --name MammoSoon-RightPC-Setup `
    --icon "$IcoPath" `
    @SetupVersionArgs `
    --distpath "$DistDir" `
    --workpath "$PyWorkDir" `
    --specpath "$PySpecDir" `
    --paths "$RightPcDir" `
    --hidden-import bridge.ris_bridge_setup `
    --add-data "$IcoPath;assets" `
    --add-data "$BridgeExe;payload" `
    --add-data "$JarPath;payload" `
    --add-data "$SelectorsPath;payload" `
    --add-data "$ExtDir;payload\chrome-extension" `
    --exclude-module PySide6 `
    --exclude-module rapidocr_onnxruntime `
    --exclude-module onnxruntime `
    "$InstallerPy"

if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed for MammoSoon-RightPC-Setup.exe (exit $LASTEXITCODE)"
}

# 4. Verify persistence on disk
Write-Host "[4/4] Verifying built binaries..."
Start-Sleep -Seconds 4
if (-not (Test-Path -LiteralPath $BridgeExe)) {
    throw "MammoRisBridge.exe missing after build: $BridgeExe"
}
if (-not (Test-Path -LiteralPath $SetupExe)) {
    throw "MammoSoon-RightPC-Setup.exe missing after build: $SetupExe"
}

Write-Host ""
Write-Host "[SUCCESS] Right-PC binaries ready:"
Write-Host "  1. Standalone Bridge : $BridgeExe ($((Get-Item $BridgeExe).Length) bytes)"
Write-Host "  2. GUI Installer     : $SetupExe ($((Get-Item $SetupExe).Length) bytes)"
