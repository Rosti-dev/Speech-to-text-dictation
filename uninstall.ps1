# uninstall.ps1
# Removes VoxNote shortcuts and the per-user uninstall entry, and optionally
# removes the installation files.
#
# Safe-by-default file removal:
#   * Without -RemoveFiles only shortcuts and the uninstall registry entry
#     are removed.
#   * With -RemoveFiles the whole folder is deleted ONLY when the install
#     marker exists, the registry InstallLocation matches this folder, and
#     launch.pyw + src\__init__.py are present, and this is NOT a git
#     checkout. Otherwise source files are left intact and only venv/ and
#     models/ may be removed after confirmation.
#
# Compatible with Windows PowerShell 5.1 and PowerShell 7+.
#
# Exit codes:
#   0  success (or cancelled by the user)
#   1  one or more removals failed

[CmdletBinding()]
param(
    [string]$ProjectRoot = $PSScriptRoot,
    [switch]$RemoveFiles,
    [switch]$Yes
)

$ErrorActionPreference = "Stop"
$script:HadError = $false

function Write-Step {
    param([string]$Message)
    Write-Host "[VoxNote] $Message" -ForegroundColor Cyan
}

function Write-Ok {
    param([string]$Message)
    Write-Host "[VoxNote] $Message" -ForegroundColor Green
}

function Write-Warn {
    param([string]$Message)
    Write-Host "[VoxNote] WARNING: $Message" -ForegroundColor Yellow
}

function Write-Err {
    param([string]$Message)
    Write-Host "[VoxNote] ERROR: $Message" -ForegroundColor Red
    $script:HadError = $true
}

function Write-Fail {
    param([string]$Message, [int]$Code = 1)
    Write-Host "[VoxNote] ERROR: $Message" -ForegroundColor Red
    exit $Code
}

function Resolve-FullPath {
    param([string]$PathValue)
    if ([string]::IsNullOrWhiteSpace($PathValue)) { return "" }
    $trimmed = $PathValue.Trim().Trim('"')
    try {
        return [System.IO.Path]::GetFullPath($trimmed)
    } catch {
        return $trimmed
    }
}

function Normalize-PathForCompare {
    param([string]$PathValue)
    if ([string]::IsNullOrWhiteSpace($PathValue)) { return "" }
    $p = $PathValue.Trim().Trim('"')
    try { $p = [System.IO.Path]::GetFullPath($p) } catch { }
    while ($p.Length -gt 3 -and ($p.EndsWith("\") -or $p.EndsWith("/"))) {
        $p = $p.Substring(0, $p.Length - 1)
    }
    return $p
}

function Set-LocationAwayFromProject {
    # Never delete a directory that is the current working directory.
    $tempDir = $env:TEMP
    if ([string]::IsNullOrWhiteSpace($tempDir) -or -not (Test-Path -LiteralPath $tempDir -PathType Container)) {
        try { $tempDir = [System.IO.Path]::GetTempPath() } catch { $tempDir = $env:SystemRoot }
    }
    if (-not [string]::IsNullOrWhiteSpace($tempDir)) {
        try {
            Set-Location -LiteralPath $tempDir
            [Environment]::CurrentDirectory = $tempDir
        } catch { }
    }
}

# ---------------------------------------------------------------------------
# Resolve root and read the registry InstallLocation BEFORE deleting the key.
# ---------------------------------------------------------------------------
if ([string]::IsNullOrWhiteSpace($ProjectRoot)) { $ProjectRoot = $PSScriptRoot }
$root = Resolve-FullPath $ProjectRoot
if ([string]::IsNullOrWhiteSpace($root)) {
    Write-Fail "Could not resolve the VoxNote project folder."
}

$uninstallKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\VoxNote"
$registeredLocation = ""
if (Test-Path -Path $uninstallKey) {
    try {
        $props = Get-ItemProperty -Path $uninstallKey -ErrorAction SilentlyContinue
        if ($null -ne $props -and ($props.PSObject.Properties.Name -contains "InstallLocation")) {
            $registeredLocation = [string]$props.InstallLocation
        }
    } catch {
        Write-Warn "Could not read existing uninstall entry: $_"
    }
}

# ---------------------------------------------------------------------------
# Evaluate the safety conditions for file removal.
# ---------------------------------------------------------------------------
$markerPath = Join-Path $root ".voxnote-install"
$launchPath = Join-Path $root "launch.pyw"
$initPath = Join-Path $root "src\__init__.py"
$venvDir = Join-Path $root "venv"
$modelsDir = Join-Path $root "models"

$hasMarker = Test-Path -LiteralPath $markerPath -PathType Leaf
$launchExists = Test-Path -LiteralPath $launchPath -PathType Leaf
$srcExists = Test-Path -LiteralPath $initPath -PathType Leaf
$isGitCheckout = Test-Path -LiteralPath (Join-Path $root ".git")
$regMatches = $false
if (-not [string]::IsNullOrWhiteSpace($registeredLocation)) {
    $regMatches = (Normalize-PathForCompare $registeredLocation) -ieq (Normalize-PathForCompare $root)
}
$hasVenv = Test-Path -LiteralPath $venvDir -PathType Container
$hasModels = Test-Path -LiteralPath $modelsDir -PathType Container

$canDeleteAll = $hasMarker -and $regMatches -and $launchExists -and $srcExists -and (-not $isGitCheckout)

# ---------------------------------------------------------------------------
# Confirmation prompt (unless -Yes).
# ---------------------------------------------------------------------------
if (-not $Yes) {
    Write-Host ""
    if ($RemoveFiles) {
        if ($canDeleteAll) {
            Write-Host "This will remove VoxNote shortcuts, the uninstall entry and the entire folder:" -ForegroundColor Yellow
            Write-Host "  $root" -ForegroundColor Yellow
        } else {
            if ($isGitCheckout) {
                Write-Host "This folder is a git checkout; source files will be left intact." -ForegroundColor Yellow
            } else {
                Write-Host "Full folder removal is not allowed for this folder (safety check); source files will be left intact." -ForegroundColor Yellow
            }
            Write-Host "VoxNote shortcuts and the uninstall entry will be removed." -ForegroundColor Yellow
            if ($hasVenv -or $hasModels) {
                Write-Host "The venv and models subfolders will also be removed." -ForegroundColor Yellow
            }
        }
    } else {
        Write-Host "This will remove the VoxNote shortcuts and the uninstall entry." -ForegroundColor Yellow
        Write-Host "Installed files in $root will be left intact (use -RemoveFiles to remove them)." -ForegroundColor Yellow
    }
    $answer = [string](Read-Host "Continue? [y/N]")
    if ($answer.Trim() -notmatch '^(?i)(y|yes)$') {
        Write-Step "Cancelled. Nothing was changed."
        exit 0
    }
}

# ---------------------------------------------------------------------------
# Remove shortcuts (Desktop and per-user Start Menu).
# ---------------------------------------------------------------------------
$shortcutFolders = @()
$desktopDir = [Environment]::GetFolderPath("Desktop")
if (-not [string]::IsNullOrWhiteSpace($desktopDir)) {
    $shortcutFolders += @{ Label = "Desktop"; Path = $desktopDir }
}
$programsDir = [Environment]::GetFolderPath("Programs")
if (-not [string]::IsNullOrWhiteSpace($programsDir)) {
    $shortcutFolders += @{ Label = "Start Menu"; Path = $programsDir }
}

foreach ($folder in $shortcutFolders) {
    $lnkPath = Join-Path $folder.Path "VoxNote.lnk"
    if (Test-Path -LiteralPath $lnkPath -PathType Leaf) {
        try {
            Remove-Item -LiteralPath $lnkPath -Force -ErrorAction Stop
            Write-Step "Removed $($folder.Label) shortcut: $lnkPath"
        } catch {
            Write-Err "Could not remove $($folder.Label) shortcut '$lnkPath': $_"
        }
    } else {
        Write-Step "$($folder.Label) shortcut not present: $lnkPath"
    }
}

# ---------------------------------------------------------------------------
# Remove the per-user uninstall registry entry.
# ---------------------------------------------------------------------------
if (Test-Path -Path $uninstallKey) {
    try {
        Remove-Item -Path $uninstallKey -Recurse -Force -ErrorAction Stop
        Write-Step "Removed uninstall entry: $uninstallKey"
    } catch {
        Write-Err "Could not remove uninstall entry '$uninstallKey': $_"
    }
} else {
    Write-Step "Uninstall entry not present: $uninstallKey"
}

# ---------------------------------------------------------------------------
# Optional file removal.
# ---------------------------------------------------------------------------
function Remove-Directory {
    param(
        [string]$DirPath,
        [string]$Label
    )
    if (-not (Test-Path -LiteralPath $DirPath)) {
        Write-Step "$Label not present: $DirPath"
        return
    }
    try {
        $item = Get-Item -LiteralPath $DirPath -Force -ErrorAction Stop
        if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
            # Remove the link itself, never the contents it points at.
            [System.IO.Directory]::Delete($DirPath, $false)
            Write-Step "Removed $Label link: $DirPath"
            return
        }
        Remove-Item -LiteralPath $DirPath -Recurse -Force -ErrorAction Stop
        Write-Step "Removed ${Label}: $DirPath"
    } catch {
        Write-Err "Could not remove ${Label} '$DirPath': $_"
    }
}

if (-not $RemoveFiles) {
    Write-Step "Skipping file removal (-RemoveFiles not specified). Source files, venv and models were left intact."
} else {
    if ($canDeleteAll) {
        Write-Step "Removing VoxNote installation folder: $root"
        Set-LocationAwayFromProject
        try {
            Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction Stop
            Write-Ok "Removed installation folder: $root"
        } catch {
            Write-Err "Could not remove installation folder '$root': $_"
        }
    } else {
        if ($isGitCheckout) {
            Write-Warn "Git checkout detected (.git present): leaving source checkout intact; only venv and models will be removed."
        } else {
            $reasons = @()
            if (-not $hasMarker) { $reasons += "install marker .voxnote-install is missing" }
            if (-not $regMatches) { $reasons += "uninstall entry InstallLocation does not match this folder" }
            if (-not $launchExists) { $reasons += "launch.pyw is missing" }
            if (-not $srcExists) { $reasons += "src\__init__.py is missing" }
            $reasonText = "unknown reason"
            if ($reasons.Count -gt 0) { $reasonText = ($reasons -join "; ") }
            Write-Warn "Safety check prevented full folder removal ($reasonText). Source files will be left intact."
        }
        if ($hasVenv -or $hasModels) {
            Set-LocationAwayFromProject
            if ($hasVenv) { Remove-Directory -DirPath $venvDir -Label "virtual environment" }
            if ($hasModels) { Remove-Directory -DirPath $modelsDir -Label "downloaded models" }
        } else {
            Write-Step "No venv or models subfolders found to remove."
        }
    }
}

Write-Host ""
if ($script:HadError) {
    Write-Host "[VoxNote] Uninstall finished with errors." -ForegroundColor Red
    exit 1
}
Write-Ok "Uninstall complete."
exit 0
