param([string]$Python = 'python')
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$work = Join-Path $root 'build\ris-probe'
$deps = Join-Path $work 'deps'
$license = Join-Path $deps 'xlrd-2.0.2.dist-info\LICENSE'
if (-not (Test-Path -LiteralPath $license)) {
    throw "Install xlrd==2.0.2 under $deps before building (see README.md)"
}
$fw = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319'
$reader = Join-Path $work 'PacsColumns.exe'
& "$fw\csc.exe" /nologo /codepage:65001 "/r:$fw\WPF\UIAutomationClient.dll" "/r:$fw\WPF\UIAutomationTypes.dll" "/r:$fw\WPF\WindowsBase.dll" "/out:$reader" (Join-Path $PSScriptRoot 'PacsColumns.cs') (Join-Path $PSScriptRoot 'PacsLocate.cs')
if ($LASTEXITCODE -ne 0) { throw 'PACS column reader build failed' }
& $Python -m PyInstaller --add-binary "$reader;." --onefile --noconsole --noconfirm --name MammoSoon-RIS-Probe `
    --icon (Join-Path $root 'workstation\mammo_soon.ico') `
    --workpath $work --specpath $work --distpath (Join-Path $root 'dist') `
    --paths $deps --add-data "$license;licenses/xlrd" --paths (Join-Path $root 'right-pc') (Join-Path $PSScriptRoot 'ris_probe.py')
if ($LASTEXITCODE -ne 0) { throw 'RIS probe build failed' }
