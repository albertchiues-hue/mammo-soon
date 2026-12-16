param([string]$ReaderSource = (Join-Path $env:USERPROFILE '.gemini\antigravity\scratch\infinitt_preview_reader\Watch-InfinittPreview.ps1'))
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$work = Join-Path $root 'build\ris-probe'
New-Item -ItemType Directory -Force -Path $work | Out-Null
$fw = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319'
$out = Join-Path $work 'PacsBatch.exe'
# Reuse the supplied reader's own metadata query and classification. Its
# local preview provider stays installed on this workstation, unmodified.
$adapter = Join-Path $work 'StudySummary.ps1'
$sourceHash = '06782697B8743CDB9860F83894872311A9FF1BFA91F2AB28A391077DB47CC303'
$script = "exit 10"
if (Test-Path -LiteralPath $ReaderSource) {
    if ((Get-FileHash -LiteralPath $ReaderSource -Algorithm SHA256).Hash -ne $sourceHash) {
        throw 'Preview provider has changed. Review the interface before updating the integration.'
    }
    $source = Get-Content -LiteralPath $ReaderSource -Encoding UTF8 -Raw
    $functions = [regex]::Matches($source, '(?ms)^function (?:First-NonEmpty|Map-ViewCodeToShort|Parse-ImageInfo2|Resolve-Laterality|Query-WdoStudySummary|Get-DefaultUserKey) \{.*?^\}')
    if ($functions.Count -ne 6) { throw 'Expected six Preview Reader functions.' }
    $parts = ($functions | ForEach-Object { $_.Value }) -join [Environment]::NewLine
    # Keep platform certificate verification and the caller's own permissions.
    $parts = $parts.Replace('[InfinittPreviewReader]::EnableTlsAndTrustInternal()', '[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12')
    # WDO answers STUDY_INFO3 only with the provider's <user> block, so keep it, but
    # never fall back to another person's account when no PACS profile is found.
    $parts = [regex]::Replace($parts, "(?m)^(\s*)return '[0-9]+'\s*$", "`$1return ''")
    $parts = $parts.Replace('-UseBasicParsing -TimeoutSec 5','-UseBasicParsing -UseDefaultCredentials -MaximumRedirection 0 -TimeoutSec 5')
    $parts = $parts.Replace('$studyMod = if', 'Assert-CurrentStudy $stNode $wdoXml $TargetStudyKey; $studyMod = if')
    $endpoint = [regex]::Match($source, '(?m)^\$defaultWdoUrl = ''(https://[a-z0-9.-]+/[\w./-]+\.svc)''').Groups[1].Value
    if (-not $endpoint -or $parts -match 'EnableTlsAndTrustInternal|ReadProcessMemory|return ''[0-9]+''' -or $parts -notmatch '<user_key>\$WdoUserKey</user_key>') {
        throw 'Unexpected study query configuration.'
    }
    $template = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'StudySummary.ps1') -Encoding UTF8 -Raw
    $script = $template.Replace('# PROVIDER-FUNCTIONS', $parts).Replace('SITE-URL', $endpoint).Replace('PROVIDER-HASH', $sourceHash)
} else { Write-Warning 'No local provider. Building with manual side entry only.' }
[IO.File]::WriteAllText($adapter, $script, [Text.UTF8Encoding]::new($true))
$hash = (Get-FileHash -LiteralPath $adapter -Algorithm SHA256).Hash
$site = Join-Path $work 'StudyService.cs'
Set-Content -LiteralPath $site -Value ('static class StudyService { internal const string Hash = "' + $hash + '"; }') -Encoding ASCII
$sources = 'PacsBatch.cs', 'PreviewKey.cs', 'BiRads.cs', 'PacsSession.cs', 'PacsLocate.cs' | ForEach-Object { Join-Path $PSScriptRoot $_ }
$sources += $site
& "$fw\csc.exe" /nologo /codepage:65001 "/r:$fw\WPF\UIAutomationClient.dll" "/r:$fw\WPF\UIAutomationTypes.dll" "/r:$fw\WPF\WindowsBase.dll" "/out:$out" $sources
if ($LASTEXITCODE -ne 0) { throw 'PACS batch build failed' }
