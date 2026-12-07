<#
.SYNOPSIS
  Native Windows PowerShell installer for the /roadmap skill.
.DESCRIPTION
  Auto-detects installed coding CLIs (Claude Code, Codex, AGY/Agents, Grok)
  and copies the standalone /roadmap skill into each detected skills directory.
.EXAMPLE
  .\install.ps1
  .\install.ps1 -Targets "$HOME\.claude\skills,$HOME\.codex\skills"
  .\install.ps1 -Uninstall
#>
[CmdletBinding()]
param(
  [switch]$Uninstall,
  [string]$Targets = ""
)

$ErrorActionPreference = "Stop"
$SkillName = "roadmap"
$SrcDir = Split-Path -Parent $MyInvocation.MyCommand.Path

if (-not (Test-Path (Join-Path $SrcDir "SKILL.md")) -or -not (Test-Path (Join-Path $SrcDir "scripts\roadmap.py"))) {
  throw "Run install.ps1 from inside the cloned roadmap repository."
}

if (-not (Get-Command python -ErrorAction SilentlyContinue) -and -not (Get-Command py -ErrorAction SilentlyContinue)) {
  Write-Warning "Python 3.10+ was not found on PATH. Install Python 3.10+ to run scripts\roadmap.py."
}

$TargetRoots = New-Object System.Collections.Generic.List[string]
function Add-TargetRoot([string]$PathStr) {
  if ([string]::IsNullOrWhiteSpace($PathStr)) { return }
  $expanded = $PathStr -replace '^~', $HOME
  if (-not $TargetRoots.Contains($expanded)) {
    $TargetRoots.Add($expanded)
  }
}

if (-not [string]::IsNullOrWhiteSpace($Targets)) {
  foreach ($t in ($Targets -split ",")) { Add-TargetRoot $t.Trim() }
} else {
  if ((Get-Command claude -ErrorAction SilentlyContinue) -or (Test-Path (Join-Path $HOME ".claude"))) {
    Add-TargetRoot (Join-Path $HOME ".claude\skills")
  }
  if ((Get-Command codex -ErrorAction SilentlyContinue) -or (Test-Path (Join-Path $HOME ".codex"))) {
    Add-TargetRoot (Join-Path $HOME ".codex\skills")
  }
  if ((Get-Command agy -ErrorAction SilentlyContinue) -or (Test-Path (Join-Path $HOME ".agents"))) {
    Add-TargetRoot (Join-Path $HOME ".agents\skills")
  }
  if (Test-Path (Join-Path $HOME ".gemini\antigravity-cli")) {
    Add-TargetRoot (Join-Path $HOME ".gemini\antigravity-cli\skills")
  }
  if ((Get-Command grok -ErrorAction SilentlyContinue) -or (Test-Path (Join-Path $HOME ".grok"))) {
    Add-TargetRoot (Join-Path $HOME ".grok\skills")
  }
  if ($TargetRoots.Count -eq 0) {
    Add-TargetRoot (Join-Path $HOME ".agents\skills")
  }
}

function Test-SameDir([string]$A, [string]$B) {
  if (-not (Test-Path $A) -or -not (Test-Path $B)) { return $false }
  return ((Resolve-Path $A).Path.TrimEnd("\") -ieq (Resolve-Path $B).Path.TrimEnd("\"))
}

$ActionLabel = if ($Uninstall) { "uninstall" } else { "install" }
Write-Host "Roadmap Skill ($ActionLabel · Windows copy mode)"

foreach ($root in $TargetRoots) {
  $dest = Join-Path $root $SkillName
  if (Test-SameDir $dest $SrcDir) {
    Write-Host "  [in-place] $dest (source repository; left untouched)"
    continue
  }
  if ($Uninstall) {
    if (Test-Path $dest) {
      Remove-Item -Recurse -Force $dest
      Write-Host "  [removed]  $dest"
    } else {
      Write-Host "  [skip]     $dest (not installed)"
    }
    continue
  }

  New-Item -ItemType Directory -Force -Path $root | Out-Null
  if (Test-Path $dest) { Remove-Item -Recurse -Force $dest }
  New-Item -ItemType Directory -Force -Path (Join-Path $dest "scripts") | Out-Null

  Copy-Item (Join-Path $SrcDir "SKILL.md") (Join-Path $dest "SKILL.md")
  Copy-Item (Join-Path $SrcDir "WORKFLOW.md") (Join-Path $dest "WORKFLOW.md")
  Copy-Item (Join-Path $SrcDir "scripts\roadmap.py") (Join-Path $dest "scripts\roadmap.py")
  Copy-Item (Join-Path $SrcDir "scripts\board_template.html") (Join-Path $dest "scripts\board_template.html")
  if (Test-Path (Join-Path $SrcDir "scripts\commits_template.html")) {
    Copy-Item (Join-Path $SrcDir "scripts\commits_template.html") (Join-Path $dest "scripts\commits_template.html")
  }
  if (Test-Path (Join-Path $SrcDir "scripts\analytics_template.html")) {
    Copy-Item (Join-Path $SrcDir "scripts\analytics_template.html") (Join-Path $dest "scripts\analytics_template.html")
  }
  if (Test-Path (Join-Path $SrcDir "scripts\roadmap_pkg")) {
    Copy-Item -Recurse (Join-Path $SrcDir "scripts\roadmap_pkg") (Join-Path $dest "scripts\roadmap_pkg")
    $pycache = Join-Path $dest "scripts\roadmap_pkg\__pycache__"
    if (Test-Path $pycache) { Remove-Item -Recurse -Force $pycache }
  }
  if (Test-Path (Join-Path $SrcDir "audit")) {
    Copy-Item -Recurse (Join-Path $SrcDir "audit") (Join-Path $dest "audit")
  }
  Write-Host "  [copied]   $dest"
}

if (-not $Uninstall) {
  Write-Host ""
  Write-Host "Done! Invoke /roadmap in any repository, or run directly:"
  Write-Host "  python `"$SrcDir\scripts\roadmap.py`" board --open ROADMAP.md"
}
