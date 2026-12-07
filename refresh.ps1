# One-click PowerShell wrapper for Rentora Quick Refresh Pull
$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $RepoRoot

if (Test-Path ".\.venv\Scripts\python.exe") {
    .\.venv\Scripts\python.exe scripts\quick_refresh.py
} else {
    python scripts\quick_refresh.py
}
