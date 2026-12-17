# Builds one Mammo Soon release into dist\v<VERSION>\ (workstation zip + right-PC installer),
# then puts the installers in 安裝檔\workstation\ and 安裝檔\右邊電腦用\, replacing older versions there.
#
# The version comes only from the VERSION file at the repo root. Every program's own version
# constant must match it, and a version that already has a dist\v<VERSION> folder or an existing git tag is refused: one version number always means one build.
#
# To release: bump VERSION and the constants listed in $VersionSources, commit, then run
#   powershell -ExecutionPolicy Bypass -File .\Build-Release.ps1
$ErrorActionPreference = 'Stop'

# Endpoint antivirus (Bitdefender here) briefly locks files that were just written, such as the
# freshly built cv2.pyd, so reading them for the zip can fail with "being used by another process".
# Retry such a step a few times with a growing pause instead of failing the whole release.
function Invoke-WithRetry([scriptblock]$Step, [string]$What, [scriptblock]$Cleanup = {}, [int]$Tries = 10) {
    for ($try = 1; ; $try++) {
        try {
            & $Step
            return
        } catch {
            if ($try -ge $Tries -or $_.Exception.Message -notmatch 'being used by another process|access .*denied|存取被拒') {
                throw
            }
            Write-Warning "$What failed ($try/$Tries), retrying: $($_.Exception.Message)"
            & $Cleanup
            Start-Sleep -Seconds (5 * $try)
        }
    }
}

# Zip a folder (entries start with the folder's own name, like Compress-Archive -Path).
# OneDrive and antivirus briefly lock files that were just written, and Compress-Archive then
# restarts from scratch on any single locked file. Here each file is opened with full sharing
# and retried on its own. OneDrive's desktop.ini files are left out.
function New-FolderZip([string]$Folder, [string]$ZipPath) {
    Add-Type -AssemblyName System.IO.Compression, System.IO.Compression.FileSystem
    $base = Split-Path -Parent $Folder
    $zip = [IO.Compression.ZipFile]::Open($ZipPath, [IO.Compression.ZipArchiveMode]::Create)
    try {
        foreach ($f in Get-ChildItem -LiteralPath $Folder -Recurse -File -Force) {
            if ($f.Name -ieq 'desktop.ini') { continue }
            $rel = $f.FullName.Substring($base.Length + 1).Replace('\', '/')
            for ($try = 1; ; $try++) {
                try {
                    $src = [IO.File]::Open($f.FullName, [IO.FileMode]::Open, [IO.FileAccess]::Read,
                        [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete)
                    break
                } catch [IO.IOException] {
                    if ($try -ge 30) { throw }
                    Start-Sleep -Milliseconds (200 * $try)
                }
            }
            try {
                $entry = $zip.CreateEntry($rel, [IO.Compression.CompressionLevel]::Optimal)
                $entry.LastWriteTime = $f.LastWriteTime
                $dst = $entry.Open()
                try { $src.CopyTo($dst) } finally { $dst.Dispose() }
            } finally { $src.Dispose() }
        }
    } finally { $zip.Dispose() }
}

$RootDir = $PSScriptRoot
$Version = (Get-Content -LiteralPath (Join-Path $RootDir 'VERSION') -Raw).Trim()
if ($Version -notmatch '^\d+\.\d+\.\d+$') {
    throw "VERSION must look like 1.2.3, got '$Version'"
}

# 1. Every program reports the same version
$VersionSources = @(
    @{ Path = 'workstation\__init__.py'; Pattern = '__version__\s*=\s*"([^"]+)"' },
    @{ Path = 'right-pc\app\__init__.py'; Pattern = '__version__\s*=\s*"([^"]+)"' },
    @{ Path = 'right-pc\installer\installer.py'; Pattern = '(?m)^APP_VERSION\s*=\s*"([^"]+)"' }
)
foreach ($src in $VersionSources) {
    $text = Get-Content -LiteralPath (Join-Path $RootDir $src.Path) -Raw -Encoding UTF8
    $m = [regex]::Match($text, $src.Pattern)
    if (-not $m.Success) { throw "No version found in $($src.Path)" }
    if ($m.Groups[1].Value -ne $Version) {
        throw "$($src.Path) says $($m.Groups[1].Value) but VERSION says $Version"
    }
}

# 2. A version is built once
$OutDir = Join-Path $RootDir "dist\v$Version"
if (Test-Path -LiteralPath $OutDir) {
    throw "dist\v$Version already exists. Bump VERSION instead of rebuilding the same version."
}
$GitExe = (Get-Command git -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -First 1)
if (-not $GitExe) {
    foreach ($cand in @(
        (Join-Path $env:LOCALAPPDATA 'Programs\Git\cmd\git.exe'),
        'C:\Program Files\Git\cmd\git.exe',
        'C:\Program Files (x86)\Git\cmd\git.exe'
    )) {
        if (Test-Path -LiteralPath $cand) { $GitExe = $cand; break }
    }
}
if (-not $GitExe) { throw 'git.exe not found' }

$Commit = (& $GitExe -C $RootDir rev-parse HEAD).Trim()
$Dirty = [bool](& $GitExe -C $RootDir status --porcelain --untracked-files=no)
$TagCommit = & $GitExe -C $RootDir rev-parse -q --verify "refs/tags/v$Version^{commit}" 2>$null
if ($TagCommit) {
    throw "Tag v$Version already exists ($TagCommit). Do not rebuild a published version."
}

# 3. Windows version resources, so the exe's Properties > Details tab shows the version
$BuildDir = Join-Path $RootDir "build\release-$Version"
New-Item -ItemType Directory -Path $BuildDir -Force | Out-Null
$Nums = ($Version.Split('.') + '0') -join ', '
function New-VersionFile([string]$Name, [string]$Description, [string]$FileName) {
    $path = Join-Path $BuildDir "version_$Name.txt"
    @"
VSVersionInfo(
  ffi=FixedFileInfo(filevers=($Nums), prodvers=($Nums), mask=0x3f, flags=0x0, OS=0x40004,
                    fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', 'Mammo Soon'),
      StringStruct('FileDescription', '$Description'),
      StringStruct('FileVersion', '$Version'),
      StringStruct('InternalName', '$Name'),
      StringStruct('OriginalFilename', '$FileName'),
      StringStruct('ProductName', 'Mammo Soon'),
      StringStruct('ProductVersion', '$Version')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"@ | Set-Content -LiteralPath $path -Encoding ASCII
    return $path
}
$WsVersion = New-VersionFile 'MammoSoon' "Mammo Soon Workstation v$Version" 'MammoSoon.exe'
$BridgeVersion = New-VersionFile 'MammoSoonRight' "Mammo Soon Right-PC v$Version" 'MammoSoonRight.exe'
$SetupVersion = New-VersionFile 'MammoSoon-RightPC-Setup' "Mammo Soon Right-PC Setup v$Version" "MammoSoon-RightPC-Setup-v$Version.exe"

New-Item -ItemType Directory -Path $OutDir | Out-Null
try {
    # 4. Workstation (left PC)
    & (Join-Path $RootDir 'workstation\build_offline_dist.ps1') -DistDir $OutDir -BuildDir (Join-Path $BuildDir 'workstation') -VersionFile $WsVersion
    if ($LASTEXITCODE -ne 0) { throw "Workstation build failed ($LASTEXITCODE)" }
    $Selftest = Join-Path $OutDir 'MammoSoon\selftest_result.txt'
    if (-not (Select-String -LiteralPath $Selftest -SimpleMatch "Mammo Soon v$Version" -Quiet)) {
        throw "Packaged workstation does not report v$Version"
    }
    Copy-Item -LiteralPath (Join-Path $RootDir 'workstation\Check-MammoOCR.cmd') -Destination (Join-Path $OutDir 'MammoSoon')
    $WsZip = Join-Path $OutDir "MammoSoon-Workstation-v$Version.zip"
    Invoke-WithRetry -What 'Workstation zip' -Step {
        New-FolderZip (Join-Path $OutDir 'MammoSoon') $WsZip
    } -Cleanup { Remove-Item -LiteralPath $WsZip -Force -ErrorAction SilentlyContinue }

    # 5. Right PC
    & (Join-Path $RootDir 'right-pc\Build-RightPcInstaller.ps1') -DistDir $OutDir -BridgeVersionFile $BridgeVersion -SetupVersionFile $SetupVersion
    Invoke-WithRetry -What 'Right-PC setup rename' -Step {
        Rename-Item -LiteralPath (Join-Path $OutDir 'MammoSoon-RightPC-Setup.exe') -NewName "MammoSoon-RightPC-Setup-v$Version.exe" -ErrorAction Stop
    }
} catch {
    # Leave no half-built folder behind: it would block a retry of the same version
    Remove-Item -LiteralPath $OutDir -Recurse -Force -ErrorAction SilentlyContinue
    throw
}

@(
    "Mammo Soon v$Version"
    "Built:  $(Get-Date -Format 'yyyy-MM-dd HH:mm')"
    "Commit: $Commit$(if ($Dirty) { ' (with uncommitted changes)' })"
) | Set-Content -LiteralPath (Join-Path $OutDir 'BUILD_INFO.txt') -Encoding UTF8

# 6. Installers for people: only the newest version is kept in 安裝檔\
$InstallerRoot = Join-Path $RootDir '安裝檔'
$WsDir = Join-Path $InstallerRoot 'workstation'
$RightDir = Join-Path $InstallerRoot '右邊電腦用'
foreach ($d in @($WsDir, $RightDir)) {
    New-Item -ItemType Directory -Path $d -Force | Out-Null
    # Never sweep unrelated files out of these user-visible directories.
    $pattern = if ($d -eq $WsDir) { '^MammoSoon-Workstation-v\d+\.\d+\.\d+\.zip$' } else { '^MammoSoon-RightPC-Setup-v\d+\.\d+\.\d+\.exe$' }
    Get-ChildItem -LiteralPath $d -File | Where-Object { $_.Name -match $pattern } | Remove-Item -Force
}
Copy-Item -LiteralPath (Join-Path $OutDir "MammoSoon-Workstation-v$Version.zip") -Destination $WsDir
Copy-Item -LiteralPath (Join-Path $OutDir "MammoSoon-RightPC-Setup-v$Version.exe") -Destination $RightDir
Copy-Item -LiteralPath (Join-Path $OutDir 'MammoSoon\Check-MammoOCR.cmd') -Destination $InstallerRoot -Force
Copy-Item -LiteralPath (Join-Path $OutDir 'BUILD_INFO.txt') -Destination (Join-Path $InstallerRoot 'BUILD_INFO.txt') -Force

Write-Host ""
Write-Host "[SUCCESS] Mammo Soon v$Version"
Get-ChildItem -LiteralPath $InstallerRoot -Recurse -File | Format-Table FullName, Length, LastWriteTime
