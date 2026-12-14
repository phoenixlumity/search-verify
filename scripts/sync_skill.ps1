param(
    [string]$WorkspaceRoot = (Get-Location).Path,
    [switch]$Global
)

$ErrorActionPreference = "Stop"
$SourceDir = [System.IO.Path]::GetFullPath((Split-Path -Parent $PSScriptRoot))
$WorkspaceTarget = [System.IO.Path]::GetFullPath((Join-Path $WorkspaceRoot ".agents\skills\search-verify"))
$GlobalTarget = [System.IO.Path]::GetFullPath((Join-Path $env:USERPROFILE ".gemini\config\skills\search-verify"))

function Copy-SkillPackage {
    param([string]$Dest)
    $ResolvedDest = [System.IO.Path]::GetFullPath($Dest)
    if ($ResolvedDest -ieq $SourceDir) {
        Write-Output "Skipped self-sync: $ResolvedDest"
        return
    }
    if (Test-Path $ResolvedDest) {
        Remove-Item -Path $ResolvedDest -Recurse -Force
    }
    New-Item -ItemType Directory -Path $ResolvedDest -Force | Out-Null

    Copy-Item -Path (Join-Path $SourceDir "SKILL.md") -Destination $ResolvedDest -Force
    foreach ($sub in @("scripts", "references", "cases")) {
        $srcSub = Join-Path $SourceDir $sub
        if (Test-Path $srcSub) {
            Copy-Item -Path $srcSub -Destination (Join-Path $ResolvedDest $sub) -Recurse -Force
        }
    }
    Get-ChildItem -Path $ResolvedDest -Recurse -Directory -Filter "__pycache__" | Remove-Item -Recurse -Force
}

Copy-SkillPackage -Dest $WorkspaceTarget

if ($Global) {
    Copy-SkillPackage -Dest $GlobalTarget
    Write-Output "Synced search-verify -> $GlobalTarget"
}
