# Offline integration test of the assembled adapter with a synthetic preview
# and SOAP response. Does not open PACS, run the provider, or use a network.
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$source = Get-Content -LiteralPath (Join-Path $root 'build\ris-probe\StudySummary.ps1') -Encoding UTF8 -Raw
$end = $source.IndexOf('# ENTRY')
if ($end -lt 0) { throw 'Missing adapter' }
. ([scriptblock]::Create($source.Substring(0, $end)))
function Get-PreviewStudy { '23' }
$script:user = '777'
function Get-DefaultUserKey { $script:user }
function Invoke-WebRequest {
    param([string]$Uri,[string]$Method,[string]$ContentType,$Headers,[byte[]]$Body,
          [switch]$UseBasicParsing,[switch]$UseDefaultCredentials,[int]$MaximumRedirection,[int]$TimeoutSec)
    $script:called++
    $payload = [Text.Encoding]::UTF8.GetString($Body)
    if ($Method -ne 'Post' -or -not $UseDefaultCredentials -or $MaximumRedirection -ne 0 -or
        $payload -match 'SYN01|00001' -or $payload -notmatch 'STUDY_INFO3' -or
        $payload -notmatch '&lt;user_key&gt;777&lt;/user_key&gt;') { throw 'Unexpected request' }
    $escaped = [System.Security.SecurityElement]::Escape($script:fixture)
    return @{Content="<Envelope><Body><ExtSearchResponse><Result>$escaped</Result></ExtSearchResponse></Body></Envelope>"}
}
$head = '<worklist><response status="SUCCESS"><study><study_key>23</study_key><access_no>SYN01</access_no><patient_id>00001</patient_id><study_dttm>2026-12-15 09:30:00</study_dttm><modality>MG</modality><series><modality>MG</modality>'
$tail = '</series></study></response></worklist>'
$r = '<instance><image_info2>' + (':' * 20) + 'R</image_info2></instance>'
$l = $r.Replace('R<','L<')
$b = $r.Replace('R<','B<')
$script:called = 0
function Check-Summary([string]$data,[string]$expected,[string]$key='-') {
    $script:fixture = $data
    $got = Get-ExamCounts "34 00001 SYN01 20261215 $key"
    if ($expected -ne $got) { throw "Case $script:called expected $expected, got $got" }
}
Check-Summary ($head+$r+$tail) 'OK 23 1 0 0 0'
Check-Summary ($head+$l+$tail) 'OK 23 0 1 0 0'
Check-Summary ($head+$r+$r+$l+$tail) 'OK 23 2 1 0 0'
Check-Summary ($head+$l+$l+$r+$tail) 'OK 23 1 2 0 0'
Check-Summary ($head+$b+$tail) 'OK 23 0 0 1 0'
Check-Summary ($head+$r+'<instance/>'+$tail) 'OK 23 1 0 0 1'
Check-Summary ($head+$r+'</series><series><modality>SR</modality>'+$l+$tail) 'OK 23 1 0 0 0'
Check-Summary ($head.Replace('SYN01','SYN02')+$r+$tail) 'MISMATCH'
Check-Summary ($head.Replace('00001','00002')+$r+$tail) 'MISMATCH'
Check-Summary ($head.Replace('2026-12-15','2026-12-16')+$r+$tail) 'MISMATCH'
Check-Summary ($head.Replace('SYN01','')+$r+$tail) 'MISMATCH'
Check-Summary ($head.Replace('SYN01','')+$r+$tail) 'OK 23 1 0 0 0' '23'
Check-Summary ($head+'<series_desc>PHANTOM</series_desc>'+$r+$tail) 'INVALID'
Check-Summary ($head+'<instance_count>2</instance_count>'+$r+$tail) 'INVALID'
Check-Summary ($head+$tail) 'INVALID'
Check-Summary ($head.Replace('MG','CT')+$l+$tail) 'INVALID'
# Real mammography studies list a dose/CAD SR beside the images.
Check-Summary ($head.Replace('<modality>MG</modality><series>','<modality>MG\SR</modality><series>')+$r+$l+$tail) 'OK 23 1 1 0 0'
# No PACS profile on this workstation: no request, and no fallback account.
$script:user = ''
$before = $script:called
if ((Get-ExamCounts '34 00001 SYN01 20261215 -') -ne 'AUTH' -or $script:called -ne $before) { throw 'Missing profile case' }
if ($script:called -ne 17) { throw 'Test provider did not run' }
Write-Output "Preview adapter: $script:called offline cases passed"
