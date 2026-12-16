# Template assembled by Build-Batch.ps1. Input and output are private pipes.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

# PROVIDER-FUNCTIONS

function Assert-CurrentStudy($study, $xml, $key) {
    if ($xml.SelectNodes("//study[study_key='$key']").Count -ne 1) { throw 'MISMATCH' }
    $bound = $false
    # G3 WDO names the accession `access_no` and the study time `study_dttm`.
    foreach ($field in $study.SelectNodes('access_no|accession_no|accession_number|acc_no|accession')) {
        $value = $field.InnerText.Trim()
        if (-not $value) { continue }
        if ($value -cne $examAcc) { throw 'MISMATCH' }
        $bound = $true
    }
    if (-not $bound -and -not $listedKey) { throw 'MISMATCH' }
    foreach ($field in $study.SelectNodes('patient_id|pat_id')) {
        if ($field.InnerText.Trim() -and $field.InnerText.Trim() -cne $examPatient) { throw 'MISMATCH' }
    }
    foreach ($field in $study.SelectNodes('study_dttm|study_date')) {
        $value = $field.InnerText.Trim()
        if ($value -and (($value -split '[ T]')[0] -replace '[-./]', '') -ne $examDay) { throw 'MISMATCH' }
    }
    foreach ($node in @($study) + @($study.SelectNodes('series'))) {
        $actual = $node.SelectNodes('.//instance').Count
        foreach ($count in $node.SelectNodes('instance_count|number_of_instances')) {
            if ($count.InnerText -and [int]$count.InnerText -ne $actual) { throw 'INCOMPLETE' }
        }
    }
}

function Get-PreviewStudy {
    $path = Join-Path $env:USERPROFILE '.gemini\antigravity\scratch\infinitt_preview_reader\Watch-InfinittPreview.ps1'
    $locked = [IO.File]::OpenRead($path)
    try {
        if ((Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -ne 'PROVIDER-HASH') { throw 'PROVIDER' }
        $snapshot = (& $path -Once -Json -NoWdo | Out-String) | ConvertFrom-Json
        if (-not $snapshot.ProcessRunning -or -not $snapshot.HasPreview -or $snapshot.Error -or
            $snapshot.Pid -ne $examProcess -or ($snapshot.Modality -and $snapshot.Modality -ne 'MG')) {
            throw 'NO_PREVIEW'
        }
        $acquired = "$($snapshot.AcqDateTime)" -replace '[./-]', ''
        if ($acquired -match '^\d{8}' -and $Matches[0] -ne $examDay) { throw 'MISMATCH' }
        return "$($snapshot.StudyKey)"
    } finally { $locked.Dispose() }
}

function Get-ExamCounts {
    param([string]$Line)
    if ($Line -notmatch '^([0-9]+) ([0-9]{4,16}) ([a-zA-Z0-9][a-zA-Z0-9._/-]{4,63}) ([0-9]{8}) (-|[1-9][0-9]{0,19})$') {
        return 'INVALID'
    }
    $examProcess, $examPatient, $examAcc, $examDay, $key = $Matches[1], $Matches[2], $Matches[3], $Matches[4], $Matches[5]
    $listedKey = $key -ne '-'
    if (-not $listedKey) {
        try { $key = Get-PreviewStudy } catch {
            if ($_.Exception.Message -eq 'MISMATCH') { return 'MISMATCH' }
            return 'NO_PREVIEW'
        }
    }
    if ($key -notmatch '^[1-9][0-9]{0,19}$') { return 'NO_PREVIEW' }
    # The provider identifies the request with the PACS user most recently signed in
    # on this workstation, as G3PACS itself does. There is no fallback account.
    $user = Get-DefaultUserKey
    if ($user -notmatch '^[1-9][0-9]{0,19}$') { return 'AUTH' }
    $summary = Query-WdoStudySummary -TargetStudyKey $key -EndpointUrl 'SITE-URL' -WdoUserKey $user
    if (-not $summary.Success) {
        if ($summary.Error -eq 'MISMATCH') { return 'MISMATCH' }
        if ($summary.Error -match '401|403') { return 'AUTH' }
        if ($summary.Error -match 'SSL|TLS|憑證') { return 'TLS' }
        if ($summary.Error -eq 'INCOMPLETE') { return 'INVALID' }
        return 'SERVICE'
    }
    if ($summary.StudyKey -ne $key -or @("$($summary.Modality)" -split '\\') -notcontains 'MG' -or $summary.TotalImageCount -le 0 -or
        $summary.MidlineCount -or $summary.Warning -match 'Phantom|QC' -or
        $summary.Images.Count -ne $summary.TotalImageCount -or
        ($summary.RightCount + $summary.LeftCount + $summary.BilateralCount + $summary.UnknownCount) -ne $summary.TotalImageCount) {
        return 'INVALID'
    }
    foreach ($image in $summary.Images) {
        if ($image.Modality -ne 'MG') { return 'INVALID' }
    }
    return "OK $key $($summary.RightCount) $($summary.LeftCount) $($summary.BilateralCount) $($summary.UnknownCount)"
}

# ENTRY
try { [Console]::WriteLine([string](Get-ExamCounts ([Console]::ReadLine()))) }
catch { [Console]::WriteLine('INVALID') }
