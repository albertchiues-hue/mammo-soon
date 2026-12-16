# Build the standalone prior-sync window only. No RIS bridge or installer.
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'
$build = Join-Path $root 'build\priors'
$probeDir = Join-Path $root 'tools\ris-probe'
& (Join-Path $probeDir 'Build-Batch.ps1')
$batchExe = Join-Path $root 'build\ris-probe\PacsBatch.exe'
& $python -c "import xlrd"
if ($LASTEXITCODE -ne 0) { throw 'Install xlrd in .venv before building prior lookup.' }
& $python -m PyInstaller `
    --noconfirm --onefile --noconsole --name MammoSoon-Priors `
    --icon (Join-Path $root 'workstation\mammo_soon.ico') `
    --workpath (Join-Path $build 'temp') --specpath $build `
    --distpath (Join-Path $build 'preview') --paths $PSScriptRoot `
    --paths "$probeDir" --hidden-import pacs_probe --add-binary "$batchExe;." `
    (Join-Path $PSScriptRoot 'prior_app.py')
if ($LASTEXITCODE -ne 0) { throw 'Prior sync build failed' }
