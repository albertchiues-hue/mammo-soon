# Build the standalone prior-sync window only. No RIS bridge or installer.
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'
$build = Join-Path $root 'build\priors'
& $python -m PyInstaller `
    --noconfirm --onefile --noconsole --name MammoSoon-Priors `
    --icon (Join-Path $root 'workstation\mammo_soon.ico') `
    --workpath (Join-Path $build 'temp') --specpath $build `
    --distpath (Join-Path $build 'preview') --paths $PSScriptRoot `
    (Join-Path $PSScriptRoot 'prior_app.py')
if ($LASTEXITCODE -ne 0) { throw 'Prior sync build failed' }
