# Build the standalone prior-sync window only. No RIS bridge or installer.
param([string]$Python, [string]$OutputName = 'preview')
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
if (-not $Python) { $Python = Join-Path $root '.venv\Scripts\python.exe' }
& $Python -c 'import xlrd'
if ($LASTEXITCODE -ne 0) { throw 'Install xlrd in the build environment before building prior lookup.' }
$probeDir = Join-Path $root 'tools\ris-probe'
& (Join-Path $probeDir 'Build-Batch.ps1')
$build = Join-Path $root 'build\priors'
& $Python -m PyInstaller `
    --noconfirm --onefile --noconsole --name MammoSoon-Priors `
    --icon (Join-Path $root 'workstation\mammo_soon.ico') `
    --paths "$probeDir" --hidden-import pacs_probe `
    --add-binary "$(Join-Path $root 'build\ris-probe\PacsBatch.exe');." `
    --add-data "$(Join-Path $root 'build\ris-probe\StudySummary.ps1');." `
    --workpath (Join-Path $build 'temp') --specpath $build `
    --distpath (Join-Path $build $OutputName) --paths $PSScriptRoot `
    (Join-Path $PSScriptRoot 'prior_app.py')
if ($LASTEXITCODE -ne 0) { throw 'Prior sync build failed' }
