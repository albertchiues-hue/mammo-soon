param(
    [string]$JdkDir = 'C:\Shared\jdk1.6.0_02',
    [string]$JreRtJar = 'C:\Program Files (x86)\Java\j2re1.4.2_19\lib\rt.jar'
)

$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$srcFile = Join-Path $root 'java\risbridge\RisBridgeAgent.java'
$buildDir = Join-Path $root 'build'
$distDir = Join-Path $root 'dist'
$jarPath = Join-Path $distDir 'RisBridgeAgent.jar'

$javac = Join-Path $JdkDir 'bin\javac.exe'
$jarExe = Join-Path $JdkDir 'bin\jar.exe'

if (-not (Test-Path -LiteralPath $javac)) {
    $candidates = @()
    if ($env:JAVA_HOME) { $candidates += $env:JAVA_HOME }
    $candidates += (Get-ChildItem -Path 'C:\Users\*\Java\jdk*' -Directory -ErrorAction SilentlyContinue | ForEach-Object { $_.FullName })
    $candidates += (Get-ChildItem -Path 'C:\Program Files\Java\jdk*', 'C:\Program Files (x86)\Java\jdk*' -Directory -ErrorAction SilentlyContinue | ForEach-Object { $_.FullName })
    foreach ($cand in $candidates) {
        $jCand = Join-Path $cand 'bin\javac.exe'
        $rCand = Join-Path $cand 'bin\jar.exe'
        if ((Test-Path -LiteralPath $jCand) -and (Test-Path -LiteralPath $rCand)) {
            $javac = $jCand
            $jarExe = $rCand
            break
        }
    }
    if (-not (Test-Path -LiteralPath $javac)) {
        $cmdJavac = Get-Command javac.exe -ErrorAction SilentlyContinue
        $cmdJar = Get-Command jar.exe -ErrorAction SilentlyContinue
        if ($cmdJavac -and $cmdJar) {
            $javac = $cmdJavac.Source
            $jarExe = $cmdJar.Source
        }
    }
}

if (-not (Test-Path -LiteralPath $javac)) {
    throw "找不到 javac.exe: $javac"
}
if (-not (Test-Path -LiteralPath $jarExe)) {
    throw "找不到 jar.exe: $jarExe"
}
if (-not (Test-Path -LiteralPath $JreRtJar)) {
    throw "找不到 JRE 1.4.2 rt.jar: $JreRtJar"
}

if (Test-Path -LiteralPath $buildDir) {
    Remove-Item -LiteralPath $buildDir -Recurse -Force
}
New-Item -ItemType Directory -Path $buildDir -Force | Out-Null
New-Item -ItemType Directory -Path $distDir -Force | Out-Null

Write-Host "[1/3] Compiling RisBridgeAgent.java (target 1.4)..."
& $javac -encoding UTF-8 -source 1.4 -target 1.4 -bootclasspath $JreRtJar -d $buildDir $srcFile
if ($LASTEXITCODE -ne 0) {
    throw "javac 編譯失敗 (exit $LASTEXITCODE)"
}

$mainClass = Join-Path $buildDir 'risbridge\RisBridgeAgent.class'
if (-not (Test-Path -LiteralPath $mainClass)) {
    throw "編譯後找不到 $mainClass"
}

$hdr = [System.IO.File]::ReadAllBytes($mainClass)
$majorVer = ([int]$hdr[6] -shl 8) -bor [int]$hdr[7]
Write-Host "[2/3] Class major version = $majorVer (expected 48 for Java 1.4)"
if ($majorVer -ne 48) {
    throw "Class 版本不符：預期 48 (Java 1.4)，實際 $majorVer"
}

# Version stamp read by both installers (RadSoon / PacsRisGuard): they only ever upgrade.
# Bump AGENT_VERSION in RisBridgeAgent.java whenever the jar changes.
$srcText = [System.IO.File]::ReadAllText($srcFile)
$m = [regex]::Match($srcText, 'AGENT_VERSION\s*=\s*(\d+)')
if (-not $m.Success) { throw "找不到 AGENT_VERSION" }
$agentVersion = $m.Groups[1].Value
[System.IO.File]::WriteAllText((Join-Path (Join-Path $buildDir 'risbridge') 'version.txt'), $agentVersion, [System.Text.Encoding]::ASCII)
Write-Host "      Agent version = $agentVersion"

Write-Host "[3/3] Packaging $jarPath..."
if (Test-Path -LiteralPath $jarPath) {
    Remove-Item -LiteralPath $jarPath -Force
}
& $jarExe cf $jarPath -C $buildDir .
if ($LASTEXITCODE -ne 0) {
    throw "jar 打包失敗 (exit $LASTEXITCODE)"
}

Write-Host "[OK] Built $jarPath ($((Get-Item $jarPath).Length) bytes)"
