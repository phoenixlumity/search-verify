param(
    [string]$WorkspaceRoot = (Get-Location).Path,
    [switch]$Global,
    [switch]$Force
)

$ErrorActionPreference = "Stop"
$SourceDir = Split-Path -Parent $PSScriptRoot
$WorkspaceTarget = Join-Path $WorkspaceRoot ".agents\skills\search-verify"
$GlobalTarget = Join-Path $env:USERPROFILE ".gemini\config\skills\search-verify"

$AllowlistedFiles = @(
    "SKILL.md",
    "references\source-tiers-and-traps.md",
    "cases\regression_cases.json",
    "scripts\fetch_and_extract.py",
    "scripts\verify_evidence.py",
    "scripts\sync_skill.ps1"
)

function Copy-SkillPackageSafe {
    param([string]$Dest)

    if ((Test-Path $Dest) -and -not $Force) {
        $existing = Get-ChildItem -Path $Dest -Force -ErrorAction SilentlyContinue
        if ($existing) {
            throw "Target already exists and is non-empty: $Dest. Re-run with -Force to update allowlisted files safely."
        }
    }

    foreach ($rel in $AllowlistedFiles) {
        $srcFile = Join-Path $SourceDir $rel
        $dstFile = Join-Path $Dest $rel
        $dstDir = Split-Path -Parent $dstFile
        if (-not (Test-Path $dstDir)) {
            New-Item -ItemType Directory -Path $dstDir -Force | Out-Null
        }
        Copy-Item -Path $srcFile -Destination $dstFile -Force
    }
}

Copy-SkillPackageSafe -Dest $WorkspaceTarget
Write-Output "Synced search-verify -> $WorkspaceTarget"

if ($Global) {
    Copy-SkillPackageSafe -Dest $GlobalTarget
    Write-Output "Synced search-verify -> $GlobalTarget"
}
