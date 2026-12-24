# Installation and rollback with a temporary Codex home and a local CLI fixture.
$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
. (Join-Path $project 'maintenance.ps1')
$temp = [IO.Path]::GetTempPath()
$root = Assert-TaskPath -Path (Join-Path $temp ('task-resume-fixture-' + [Guid]::NewGuid().ToString('N'))) -Boundary $temp
$user = Join-Path $root 'user'
$link = Join-Path $user '.codex'
$data = Join-Path $root 'CodexData'
$cache = Join-Path $data 'plugins\cache\skillhub-local\skillhub-quota-resume\1.0.0'
$originalCli = $env:TASK_RESUME_CODEX
$originalTarget = $env:TASK_TEST_CACHE
$originalStale = $env:TASK_TEST_STALE_FILE
$junction = $false
function Invoke-TaskFixtureInstall {
    param([bool]$ExpectSuccess)
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $log = & powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File (Join-Path $project 'install.ps1') -UserRoot $user 2>&1 | Out-String
    $actual = $LASTEXITCODE -eq 0
    $ErrorActionPreference = $previous
    if ($actual -ne $ExpectSuccess) { throw "Unexpected installer result. $log" }
    if ($env:TASK_TEST_STALE_FILE -and -not $log.Contains($env:TASK_TEST_STALE_FILE)) {
        throw "Installer did not identify the stale runtime file. $log"
    }
}
try {
    New-Item -ItemType Directory -Path $data,$user | Out-Null
    New-Item -ItemType Junction -Path $link -Target $data | Out-Null
    $junction = $true
    $env:TASK_RESUME_CODEX = Join-Path $root 'codex.cmd'
    $env:TASK_TEST_CACHE = $cache
    $env:TASK_TEST_STALE_FILE = ''
    Set-Content -Encoding Ascii -LiteralPath $env:TASK_RESUME_CODEX -Value @(
        '@echo off', 'if "%~1"=="--version" (echo codex-cli 0.1.0& exit /b 0)',
        'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0fixture.ps1"', 'exit /b %errorlevel%')
    Set-Content -Encoding Ascii -LiteralPath (Join-Path $root 'fixture.ps1') -Value @'
$ErrorActionPreference = 'Stop'
$source = Join-Path $PSScriptRoot 'CodexData\plugins\task-resume-1.0.0'
New-Item -ItemType Directory -Path $env:TASK_TEST_CACHE -Force | Out-Null
Get-ChildItem -LiteralPath $source -Force | Copy-Item -Destination $env:TASK_TEST_CACHE -Recurse -Force
if ($env:TASK_TEST_STALE_FILE) {
    Set-Content -LiteralPath (Join-Path $env:TASK_TEST_CACHE $env:TASK_TEST_STALE_FILE) -Value 'outdated'
}
'@
    $probe = & python (Join-Path $project 'skills\quota-resume\scripts\runtime_paths.py') --check | ConvertFrom-Json
    if ($probe.path -ne $env:TASK_RESUME_CODEX) { throw 'CLI fixture unavailable.' }
    Invoke-TaskFixtureInstall $false
    if (Test-Path -LiteralPath (Join-Path $data 'plugins')) { throw 'Unverified home was modified.' }
    Set-Content -Encoding Ascii -LiteralPath (Join-Path $data 'config.toml') -Value '# test home'
    Invoke-TaskFixtureInstall $true
    foreach ($leaf in @('native_dispatch.js','recovery_fast.py')) {
        $relative = "skills\quota-resume\scripts\$leaf"
        $expected = (Get-FileHash -LiteralPath (Join-Path $project $relative)).Hash
        $env:TASK_TEST_STALE_FILE = $relative
        Invoke-TaskFixtureInstall $false
        if ((Get-FileHash -LiteralPath (Join-Path $cache $relative)).Hash -ne $expected) {
            throw "Cache rollback failed for $leaf"
        }
    }
    Write-Output 'Verified relocated Codex home, missing config rejection, both stale runtime files and cache rollback.'
} finally {
    $env:TASK_RESUME_CODEX = $originalCli
    $env:TASK_TEST_CACHE = $originalTarget
    $env:TASK_TEST_STALE_FILE = $originalStale
    if ($junction -and (Get-Item -LiteralPath $link -Force).LinkType -eq 'Junction') {
        [IO.Directory]::Delete($link)
    }
    Remove-TaskArtifact -Path $root -Boundary $temp
}
