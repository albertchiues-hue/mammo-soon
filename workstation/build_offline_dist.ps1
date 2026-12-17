param(
    [string]$DistDir,
    [string]$BuildDir,
    [string]$VersionFile
)

$ErrorActionPreference = "Stop"

$RootDir = Split-Path -Parent $PSScriptRoot
$VenvPython = Join-Path $RootDir ".venv\Scripts\python.exe"
$WorkDir = Join-Path $RootDir "workstation"
if (-not $DistDir) { $DistDir = Join-Path $RootDir "dist" }
if (-not $BuildDir) { $BuildDir = Join-Path $RootDir "build" }
$VersionArgs = @()
if ($VersionFile) { $VersionArgs = @("--version-file", $VersionFile) }

if (-not (Test-Path $VenvPython)) {
    throw "Virtualenv python not found at $VenvPython"
}

Set-Location $RootDir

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

Clear-ReadOnlyFolders $BuildDir
& $VenvPython -m PyInstaller `
    --noconfirm `
    --clean `
    --onedir `
    --noconsole `
    --name "MammoSoon" `
    --icon "$WorkDir\mammo_soon.ico" `
    @VersionArgs `
    --distpath $DistDir `
    --workpath $BuildDir `
    --specpath $BuildDir `
    --paths $RootDir `
    --collect-all rapidocr_onnxruntime `
    --collect-binaries onnxruntime `
    --collect-all openvino `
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

# OpenVINO only needs its core, the CPU plugin and the ONNX frontend here: drop the GPU / NPU
# plugins, the other model-format frontends and link libraries (~170 MB of the package).
$OvLibs = Join-Path $DistDir "MammoSoon\_internal\openvino\libs"
if (Test-Path $OvLibs) {
    $OvUnused = @(
        "openvino_intel_npu_*", "openvino_intel_gpu_plugin.dll",
        "openvino_tensorflow_frontend.dll", "openvino_tensorflow_lite_frontend.dll",
        "openvino_pytorch_frontend.dll", "openvino_paddle_frontend.dll",
        "openvino_jax_frontend.dll", "openvino_gguf_frontend.dll", "cache.json", "*.lib"
    )
    foreach ($pattern in $OvUnused) {
        Get-ChildItem -Path $OvLibs -Filter $pattern -File | Remove-Item -Force
    }
}

$OutExe = Join-Path $DistDir "MammoSoon\MammoSoon.exe"
$SelftestOut = Join-Path $DistDir "MammoSoon\selftest_result.txt"
if (Test-Path $SelftestOut) { Remove-Item $SelftestOut -Force }

$proc = Start-Process -WindowStyle Hidden -FilePath $OutExe -ArgumentList "--selftest", "--selftest-out", "`"$SelftestOut`"" -Wait -PassThru
if ($proc.ExitCode -ne 0) {
    if (Test-Path $SelftestOut) { Get-Content $SelftestOut }
    Write-Error "Packaged exe selftest failed with exit code $($proc.ExitCode)"
    exit $proc.ExitCode
}

Get-Content $SelftestOut
# The packaged OCR silently falls back to ONNX Runtime (~2-3x slower) if OpenVINO fails to load
if ((Test-Path $OvLibs) -and -not (Select-String -Path $SelftestOut -SimpleMatch "OCR backend: openvino" -Quiet)) {
    Write-Error "Packaged exe did not load the OpenVINO OCR backend"
    exit 1
}
Write-Output "Build & selftest succeeded: $OutExe"
