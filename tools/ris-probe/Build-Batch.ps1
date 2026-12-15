$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$work = Join-Path $root 'build\ris-probe'
New-Item -ItemType Directory -Force -Path $work | Out-Null
$fw = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319'
$out = Join-Path $work 'PacsBatch.exe'
$sources = 'PacsBatch.cs', 'BiRads.cs', 'PacsSession.cs', 'PacsLocate.cs' | ForEach-Object { Join-Path $PSScriptRoot $_ }
& "$fw\csc.exe" /nologo /codepage:65001 "/r:$fw\WPF\UIAutomationClient.dll" "/r:$fw\WPF\UIAutomationTypes.dll" "/r:$fw\WPF\WindowsBase.dll" "/out:$out" $sources
if ($LASTEXITCODE -ne 0) { throw 'PACS batch build failed' }
