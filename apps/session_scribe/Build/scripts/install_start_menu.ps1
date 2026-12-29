# Session Scribe - Start Menu & Desktop Shortcut Installer (Tk + Qt Preview)
# - Resolves its own location via $PSScriptRoot (no hardcoded drive paths)
# - Removes/replaces ANY existing "Session Scribe*.lnk" on Desktop and recursively in Start Menu\Programs
# - Creates:
#     1. "Session Scribe.lnk"              -> Build\.venv\Scripts\pythonw.exe -m gui.app
#     2. "Session Scribe (Qt preview).lnk" -> Build\.venv\Scripts\pythonw.exe -m gui_qt.app
# - Use -Remove to delete all matching "Session Scribe*.lnk" shortcuts.

[CmdletBinding()]
param(
    [string]$AppRoot = (Split-Path -Parent $PSScriptRoot),
    [string]$StartMenuDir = [System.IO.Path]::Combine($env:APPDATA, "Microsoft\Windows\Start Menu\Programs"),
    [string]$DesktopDir = [Environment]::GetFolderPath("Desktop"),
    [switch]$Remove
)

$ErrorActionPreference = "Stop"

$pattern = "Session Scribe*.lnk"

function Remove-ExistingSessionScribeShortcuts {
    param(
        [string]$Dir,
        [bool]$Recurse,
        [string]$Label
    )
    $removed = @()
    if (-not $Dir -or -not (Test-Path -LiteralPath $Dir)) {
        return $removed
    }
    $found = if ($Recurse) {
        Get-ChildItem -LiteralPath $Dir -Filter $pattern -File -Recurse -ErrorAction SilentlyContinue
    } else {
        Get-ChildItem -LiteralPath $Dir -Filter $pattern -File -ErrorAction SilentlyContinue
    }
    foreach ($f in $found) {
        Remove-Item -LiteralPath $f.FullName -Force
        $removed += "$Label`: $($f.FullName)"
    }
    return $removed
}

$removedItems = @()
$removedItems += Remove-ExistingSessionScribeShortcuts -Dir $StartMenuDir -Recurse $true -Label "Start Menu"
$removedItems += Remove-ExistingSessionScribeShortcuts -Dir $DesktopDir -Recurse $false -Label "Desktop"

if ($Remove) {
    Write-Host "Session Scribe shortcut removal summary:"
    if ($removedItems.Count -eq 0) {
        Write-Host "  [NOT FOUND] No matching '$pattern' shortcuts found." -ForegroundColor Yellow
    } else {
        foreach ($r in $removedItems) { Write-Host "  [REMOVED] $r" -ForegroundColor Green }
    }
    exit 0
}

$resolvedAppRoot = (Resolve-Path -LiteralPath $AppRoot -ErrorAction Stop).Path
$targetPythonw = [System.IO.Path]::Combine($resolvedAppRoot, ".venv\Scripts\pythonw.exe")
$iconPath = [System.IO.Path]::Combine($resolvedAppRoot, "assets\icons\session_scribe.ico")
if (-not (Test-Path -LiteralPath $iconPath)) {
    $fallbackIcon = [System.IO.Path]::Combine($resolvedAppRoot, "assets\session_scribe.ico")
    if (Test-Path -LiteralPath $fallbackIcon) {
        $iconPath = $fallbackIcon
    }
}

if (-not (Test-Path -LiteralPath $targetPythonw)) {
    Write-Host "[ERROR] Virtual environment pythonw.exe not found at:" -ForegroundColor Red
    Write-Host "        $targetPythonw" -ForegroundColor Red
    Write-Host "Create or repair the virtual environment inside Build\.venv before installing shortcuts." -ForegroundColor Red
    exit 1
}

if (-not (Test-Path -LiteralPath $iconPath)) {
    Write-Warning "Icon file not found at: $iconPath"
}

$shortcutsSpec = @(
    @{ Name = "Session Scribe.lnk";              Args = "-m gui.app";    Desc = "Session Scribe (Classic Tk App)" },
    @{ Name = "Session Scribe (Qt preview).lnk"; Args = "-m gui_qt.app"; Desc = "Session Scribe (PySide6 Qt Preview)" }
)

$destinations = @(
    @{ Label = "Start Menu"; Dir = $StartMenuDir },
    @{ Label = "Desktop";    Dir = $DesktopDir }
)

$wshShell = New-Object -ComObject WScript.Shell
$createdItems = @()
try {
    foreach ($dest in $destinations) {
        if (-not $dest.Dir) {
            Write-Warning "Skipping $($dest.Label): target directory is empty."
            continue
        }
        if (-not (Test-Path -LiteralPath $dest.Dir)) {
            New-Item -ItemType Directory -Path $dest.Dir -Force | Out-Null
        }
        foreach ($spec in $shortcutsSpec) {
            $lnkPath = [System.IO.Path]::Combine($dest.Dir, $spec.Name)
            $shortcut = $wshShell.CreateShortcut($lnkPath)
            $shortcut.TargetPath = $targetPythonw
            $shortcut.Arguments = $spec.Args
            $shortcut.WorkingDirectory = $resolvedAppRoot
            if (Test-Path -LiteralPath $iconPath) {
                $shortcut.IconLocation = "$iconPath,0"
            }
            $shortcut.Description = $spec.Desc
            $shortcut.Save()
            [System.Runtime.InteropServices.Marshal]::ReleaseComObject($shortcut) | Out-Null
            $createdItems += "$($dest.Label): $lnkPath -> $($spec.Args)"
        }
    }
} finally {
    [System.Runtime.InteropServices.Marshal]::ReleaseComObject($wshShell) | Out-Null
}

Write-Host "Session Scribe shortcut installation summary:" -ForegroundColor Green
foreach ($r in $removedItems) { Write-Host "  [REPLACED/REMOVED] $r" -ForegroundColor Yellow }
foreach ($c in $createdItems) { Write-Host "  [CREATED] $c" -ForegroundColor Green }
Write-Host "  Target Executable : $targetPythonw"
Write-Host "  Working Directory : $resolvedAppRoot"
Write-Host "  Icon Location     : $iconPath"
