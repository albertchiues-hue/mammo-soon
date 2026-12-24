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

# OneDrive marks some folders here ReadOnly. On Windows, Python's rmtree cannot remove a
# read-only folder, so PyInstaller --clean fails with "Access is denied" on
# folders such as localpycs. Clear the attribute before each PyInstaller run.
function Clear-ReadOnlyFolders([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return }
    $ro = [IO.FileAttributes]::ReadOnly
    @(Get-Item -LiteralPath $Path -Force) + @(Get-ChildItem -LiteralPath $Path -Recurse -Directory -Force -ErrorAction SilentlyContinue) |
        Where-Object { $_.Attributes -band $ro } |
        ForEach-Object { $_.Attributes = $_.Attributes -band (-bnot $ro) }
}

New-Item -ItemType Directory -Path $DistDir -Force | Out-Null
New-Item -ItemType Directory -Path $BuildDir -Force | Out-Null

# 1. Ensure RisBridgeAgent.jar (Java 1.4.2 bridge) is up-to-date
$JavaSrcPath = Join-Path $RightPcDir 'ris_bridge\java\risbridge\RisBridgeAgent.java'
$JarPath = Join-Path $RightPcDir 'ris_bridge\dist\RisBridgeAgent.jar'
$JavaOutdated = (-not (Test-Path -LiteralPath $JarPath)) -or (
    (Get-Item -LiteralPath $JavaSrcPath).LastWriteTimeUtc -gt (Get-Item -LiteralPath $JarPath).LastWriteTimeUtc
)
if ($RebuildJava -or $JavaOutdated) {
    Write-Host "[1/4] Building RisBridgeAgent.jar..."
    & (Join-Path $RightPcDir 'ris_bridge\Build-RisBridge.ps1')
} else {
    Write-Host "[1/4] Using existing RisBridgeAgent.jar ($((Get-Item $JarPath).Length) bytes)"
}
if (-not (Test-Path -LiteralPath $JarPath)) {
    throw "Expected Java bridge missing: $JarPath"
}

# 2. Bundle MammoSoonRight.exe via PyInstaller
$RightAppExe = Join-Path $DistDir 'MammoSoonRight.exe'
$IcoPath = Join-Path $RootDir 'workstation\mammo_soon.ico'
$OdtTemplatePath = Join-Path $RightPcDir 'assets\mammo_report_template.odt'
$SelectorsPath = Join-Path $RightPcDir 'ris_bridge\ris_selectors.json'
$AppEntryPy = Join-Path $RightPcDir 'app\main.py'

if (-not (Test-Path -LiteralPath $OdtTemplatePath)) {
    throw "Missing ODT template asset: $OdtTemplatePath"
}

if (-not $SkipPyInstaller -or -not (Test-Path -LiteralPath $RightAppExe)) {
    Write-Host "[2/4] Bundling MammoSoonRight.exe with PyInstaller..."
    $probeDir = Join-Path $RootDir 'tools\ris-probe'
    & (Join-Path $probeDir 'Build-Batch.ps1')
    $batchExe = Join-Path $RootDir 'build\ris-probe\PacsBatch.exe'
    & $VenvPython -c "import xlrd"
    if ($LASTEXITCODE -ne 0) { throw 'Install xlrd in .venv before building prior lookup.' }
    Clear-ReadOnlyFolders $PyWorkDir
    & $VenvPython -m PyInstaller `
        --noconfirm `
        --clean `
        --onefile `
        --noconsole `
        --name MammoSoonRight `
        --icon "$IcoPath" `
        @BridgeVersionArgs `
        --distpath "$DistDir" `
        --workpath "$PyWorkDir" `
        --specpath "$PySpecDir" `
        --paths "$RightPcDir" `
        --paths "$RootDir" `
        --paths "$probeDir" --hidden-import pacs_probe --add-binary "$batchExe;." `
        --add-data "$(Join-Path $RootDir 'build\ris-probe\StudySummary.ps1');." `
        --hidden-import bridge.mammo_ris_inject `
        --hidden-import bridge.ris_bridge_setup `
        --hidden-import bridge.ris_private_jre `
        --hidden-import workstation.schema `
        --hidden-import workstation.clipboard_win `
        --hidden-import workstation.serial_link `
        --hidden-import workstation.link_health `
        --hidden-import workstation.search_packet `
        --add-data "$JarPath;ris_bridge" `
        --add-data "$SelectorsPath;." `
        --add-data "$IcoPath;assets" `
        --add-data "$OdtTemplatePath;assets" `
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
        --exclude-module cv2 `
        --exclude-module numpy `
        --exclude-module PIL `
        --exclude-module mss `
        --exclude-module pynput `
        --exclude-module pystray `
        --exclude-module rapidocr_onnxruntime `
        --exclude-module onnxruntime `
        --exclude-module openvino `
        "$AppEntryPy"

    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller failed for MammoSoonRight.exe (exit $LASTEXITCODE)"
    }
}
if (-not (Test-Path -LiteralPath $RightAppExe)) {
    throw "Expected output missing: $RightAppExe"
}
Write-Host "[OK] Built $RightAppExe ($((Get-Item $RightAppExe).Length) bytes)"

Write-Host "[2b/4] Running MammoSoonRight.exe --self-test..."
$RightSelfTestOut = Join-Path $BuildDir 'selftest_right_pc.txt'
if (Test-Path -LiteralPath $RightSelfTestOut) { Remove-Item -LiteralPath $RightSelfTestOut -Force }
& $VenvPython -c "import subprocess, sys; r = subprocess.run([sys.argv[1], '--self-test', '--self-test-out', sys.argv[2]], capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=60); sys.stdout.write(r.stdout or ''); sys.stderr.write(r.stderr or ''); sys.exit(r.returncode)" "$RightAppExe" "$RightSelfTestOut"
if ($LASTEXITCODE -ne 0) {
    if (Test-Path -LiteralPath $RightSelfTestOut) { Get-Content -LiteralPath $RightSelfTestOut }
    throw "MammoSoonRight.exe --self-test failed (exit $LASTEXITCODE)"
}
Get-Content -LiteralPath $RightSelfTestOut
if (-not (Select-String -LiteralPath $RightSelfTestOut -SimpleMatch 'SELF_TEST_OK' -Quiet)) {
    throw "MammoSoonRight.exe --self-test did not report SELF_TEST_OK"
}

# 3. Bundle MammoSoon-RightPC-Setup.exe via PyInstaller (contains MammoSoonRight.exe + RisBridgeAgent.jar + ris_selectors.json)
Write-Host "[3/4] Bundling MammoSoon-RightPC-Setup.exe with PyInstaller..."
$InstallerPy = Join-Path $RightPcDir 'installer\installer.py'
$SetupExe = Join-Path $DistDir 'MammoSoon-RightPC-Setup.exe'

Clear-ReadOnlyFolders $PyWorkDir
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
    --hidden-import bridge.ris_private_jre `
    --add-data "$IcoPath;assets" `
    --add-data "$RightAppExe;payload" `
    --add-data "$JarPath;payload" `
    --add-data "$SelectorsPath;payload" `
    --add-data "$(Join-Path $RightPcDir 'assets\ris_launcher.ico');payload" `
    --exclude-module PySide6 `
    --exclude-module rapidocr_onnxruntime `
    --exclude-module onnxruntime `
    "$InstallerPy"

if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed for MammoSoon-RightPC-Setup.exe (exit $LASTEXITCODE)"
}

# 4. Verify persistence on disk
Write-Host "[4/4] Verifying built binaries..."
Start-Sleep -Seconds 2
if (-not (Test-Path -LiteralPath $RightAppExe)) {
    throw "MammoSoonRight.exe missing after build: $RightAppExe"
}
if (-not (Test-Path -LiteralPath $SetupExe)) {
    throw "MammoSoon-RightPC-Setup.exe missing after build: $SetupExe"
}

Write-Host ""
Write-Host "[SUCCESS] Right-PC binaries ready:"
Write-Host "  1. Native Right-PC App : $RightAppExe ($((Get-Item $RightAppExe).Length) bytes)"
Write-Host "  2. GUI Installer       : $SetupExe ($((Get-Item $SetupExe).Length) bytes)"
