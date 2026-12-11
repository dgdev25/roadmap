<#
.SYNOPSIS
  Native Windows PowerShell installer for the /roadmap skill.
.DESCRIPTION
  Claude Code: when the `claude` CLI is on PATH, registers this repository's
  plugin marketplace and installs the `roadmap` plugin (disable with
  -NoClaudePlugin). Other coding CLIs (Codex, AGY/Agents, Antigravity, Grok)
  get a copy of the standalone skill directory
  (plugins\roadmap\skills\roadmap) in each detected skills directory.
.EXAMPLE
  .\install.ps1
  .\install.ps1 -Targets "$HOME\.codex\skills,$HOME\.agents\skills"
  .\install.ps1 -NoClaudePlugin
  .\install.ps1 -SkipPythonCheck
.NOTES
  Requires Python 3.13+ (the three newest in-support lines: 3.13, 3.14, 3.15)
  and git 2.20+. The installer stops if no supported Python is found unless
  -SkipPythonCheck is given.
  .\install.ps1 -Uninstall
#>
[CmdletBinding()]
param(
  [switch]$Uninstall,
  [string]$Targets = "",
  [switch]$NoClaudePlugin,
  [switch]$SkipPythonCheck
)

$ErrorActionPreference = "Stop"
$SkillName = "roadmap"
$PluginName = "roadmap"
$MarketplaceName = "roadmap-marketplace"
$MinPython = [version]"3.13"
# ROADMAP_INSTALL_HOME overrides the home directory (used by the install tests,
# because $HOME on Windows ignores the USERPROFILE environment variable).
$UserHome = if ($env:ROADMAP_INSTALL_HOME) { $env:ROADMAP_INSTALL_HOME } else { $HOME }
$RepoDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$SrcDir = Join-Path $RepoDir "plugins\roadmap\skills\roadmap"

if (-not (Test-Path (Join-Path $SrcDir "SKILL.md")) -or -not (Test-Path (Join-Path $SrcDir "scripts\roadmap.py"))) {
  throw "Run install.ps1 from inside the cloned roadmap repository (expected plugins\roadmap\skills\roadmap)."
}

# Find a Python that meets the minimum. Each candidate is probed, because
# `python` on Windows can be the Microsoft Store alias that only prints a hint.
function Find-SupportedPython {
  $candidates = @(@("python"), @("python3"), @("py", "-3"))
  foreach ($c in $candidates) {
    $cmd = Get-Command $c[0] -ErrorAction SilentlyContinue
    if (-not $cmd) { continue }
    $extra = @($c | Select-Object -Skip 1)
    try {
      $out = & $cmd.Source @extra -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
    } catch { continue }
    if ($LASTEXITCODE -ne 0 -or -not $out) { continue }
    try { $ver = [version]("$out".Trim()) } catch { continue }
    if ($ver -ge $MinPython) { return @{ Path = $cmd.Source; Args = $extra; Version = $ver } }
  }
  $global:LASTEXITCODE = 0
  return $null
}

$Python = $null
if (-not $Uninstall) {
  $Python = Find-SupportedPython
  if (-not $Python) {
    if ($SkipPythonCheck) {
      Write-Warning "Python $MinPython+ was not found; continuing because of -SkipPythonCheck. The skill will not run until a supported Python is installed."
    } else {
      Write-Host "Error: Python $MinPython+ is required but was not found on PATH." -ForegroundColor Red
      Write-Host "Install it with: winget install --id Python.Python.3.15 --exact   (or: scoop install python / choco install python)"
      Write-Host "then re-run, or pass -SkipPythonCheck to install anyway."
      exit 1
    }
  }
}

$HasClaude = [bool](Get-Command claude -ErrorAction SilentlyContinue)
$UseClaudePlugin = $HasClaude -and -not $NoClaudePlugin -and [string]::IsNullOrWhiteSpace($Targets)

$TargetRoots = New-Object System.Collections.Generic.List[string]
function Add-TargetRoot([string]$PathStr) {
  if ([string]::IsNullOrWhiteSpace($PathStr)) { return }
  $expanded = $PathStr -replace '^~', $UserHome
  if (-not $TargetRoots.Contains($expanded)) {
    $TargetRoots.Add($expanded)
  }
}

if (-not [string]::IsNullOrWhiteSpace($Targets)) {
  foreach ($t in ($Targets -split ",")) { Add-TargetRoot $t.Trim() }
} else {
  if (-not $UseClaudePlugin -and ($HasClaude -or (Test-Path (Join-Path $UserHome ".claude")))) {
    Add-TargetRoot (Join-Path $UserHome ".claude\skills")
  }
  if ((Get-Command codex -ErrorAction SilentlyContinue) -or (Test-Path (Join-Path $UserHome ".codex"))) {
    Add-TargetRoot (Join-Path $UserHome ".codex\skills")
  }
  if ((Get-Command agy -ErrorAction SilentlyContinue) -or (Test-Path (Join-Path $UserHome ".agents"))) {
    Add-TargetRoot (Join-Path $UserHome ".agents\skills")
  }
  if (Test-Path (Join-Path $UserHome ".gemini\antigravity-cli")) {
    Add-TargetRoot (Join-Path $UserHome ".gemini\antigravity-cli\skills")
  }
  if ((Get-Command grok -ErrorAction SilentlyContinue) -or (Test-Path (Join-Path $UserHome ".grok"))) {
    Add-TargetRoot (Join-Path $UserHome ".grok\skills")
  }
  if ($TargetRoots.Count -eq 0 -and -not $UseClaudePlugin) {
    Add-TargetRoot (Join-Path $UserHome ".agents\skills")
  }
}

function Test-SameDir([string]$A, [string]$B) {
  if (-not (Test-Path $A) -or -not (Test-Path $B)) { return $false }
  return ((Resolve-Path $A).Path.TrimEnd("\") -ieq (Resolve-Path $B).Path.TrimEnd("\"))
}

$ActionLabel = if ($Uninstall) { "uninstall" } else { "install" }
Write-Host "Roadmap Skill ($ActionLabel - Windows copy mode)"

if ($UseClaudePlugin) {
  if ($Uninstall) {
    & claude plugin uninstall "$PluginName@$MarketplaceName" *> $null
    if ($LASTEXITCODE -eq 0) { Write-Host "  [claude]   uninstalled plugin $PluginName@$MarketplaceName" }
    else { Write-Host "  [claude]   plugin $PluginName@$MarketplaceName not installed" }
    & claude plugin marketplace remove $MarketplaceName *> $null
    if ($LASTEXITCODE -eq 0) { Write-Host "  [claude]   removed marketplace $MarketplaceName" }
    $global:LASTEXITCODE = 0
  } else {
    Write-Host "  [claude]   registering marketplace $MarketplaceName from $RepoDir"
    & claude plugin marketplace add $RepoDir
    if ($LASTEXITCODE -ne 0) { throw "claude plugin marketplace add failed ($LASTEXITCODE)" }
    & claude plugin install "$PluginName@$MarketplaceName"
    if ($LASTEXITCODE -ne 0) { throw "claude plugin install failed ($LASTEXITCODE)" }
    Write-Host "  [claude]   installed plugin $PluginName@$MarketplaceName (invoke as /roadmap:roadmap)"
  }
}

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
  # Copies SKILL.md, WORKFLOW.md, scripts\roadmap.py, scripts\roadmap_pkg,
  # board/commits/analytics templates, and the bundled audit\ sub-skill.
  Copy-Item -Recurse $SrcDir $dest
  Get-ChildItem -Path $dest -Recurse -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue |
    Remove-Item -Recurse -Force
  Write-Host "  [copied]   $dest"
}

if (-not $Uninstall) {
  if ($Python) {
    $pyArgs = @($Python.Args) + @((Join-Path $SrcDir "scripts\roadmap.py"), "doctor")
    Write-Host ""
    & $Python.Path @pyArgs
    $global:LASTEXITCODE = 0
  }
  Write-Host ""
  Write-Host "Done! Invoke /roadmap in any repository, or run directly:"
  Write-Host "  python `"$SrcDir\scripts\roadmap.py`" board --open ROADMAP.md"
}
