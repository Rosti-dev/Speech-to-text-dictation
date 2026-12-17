# fix-shortcut.ps1
# Recreates the VoxNote Desktop (and optional Start Menu) shortcut that
# launches launch.pyw via pythonw.exe (silent, no terminal window).
#
# IMPORTANT: do NOT point this shortcut at start.bat.  A .lnk that
# targets a .bat file spawns a transient cmd.exe console for the
# batch processor before the .bat runs, which users see as a brief
# terminal flash on launch.  Pointing the .lnk directly at
# pythonw.exe with launch.pyw as the first argument keeps the whole
# chain under pythonw.exe (which has no console attached) and
# therefore never flashes a window.
#
# Use this script when:
#   * the .lnk on your Desktop is broken (target removed, deleted, etc.)
#   * you want a fresh shortcut after moving the VoxNote folder to a new
#     location
#   * the existing shortcut points at start.bat (which would flash a
#     terminal -- run this script to fix it)
#
# What it does:
#   1. Resolves the project root (this script's directory by default).
#   2. Locates the bundled pythonw.exe (preferred) and verifies
#      launch.pyw exists at the project root.
#   3. Removes any pre-existing shortcut with the same name on the
#      user's Desktop (or per-user Start Menu, if -CreateInStartMenu is set).
#   4. Creates a fresh .lnk via WScript.Shell with TargetPath =
#      pythonw.exe and Arguments = "<project root>\launch.pyw".
#   5. Reports success with the final shortcut path.
#
# Usage (from PowerShell):
#   powershell -ExecutionPolicy Bypass -File .\fix-shortcut.ps1
#
# Parameters:
#   -CreateInStartMenu  Also (re)create the shortcut under the current
#                       user's Start Menu Programs folder
#                       ([Environment]::GetFolderPath("Programs")).
#                       This works without elevation. The Start Menu
#                       .lnk uses the same silent pythonw.exe ->
#                       launch.pyw target, so the user's machine gets
#                       a consistent no-flash experience from both
#                       entry points.
#
# Exit codes:
#   0  success
#   1  launch.pyw not found at the project root
#   2  Desktop folder could not be resolved
#   3  WScript.Shell could not create the shortcut
#
# This script is intentionally Windows-only.  The Linux/macOS
# counterpart is a simple .desktop entry or launcher script pointing
# at start.sh.

[CmdletBinding()]
param(
    [string]$ShortcutName = "VoxNote.lnk",
    [string]$ProjectRoot = $PSScriptRoot,
    [switch]$CreateInStartMenu
)

$ErrorActionPreference = "Stop"

function Write-Step {
    param([string]$Message)
    Write-Host "[fix-shortcut] " -NoNewline -ForegroundColor Cyan
    Write-Host $Message
}

# 1. Locate launch.pyw (this script sits at the project root).  We
#    point the .lnk at launch.pyw directly, NOT at start.bat, so
#    no transient cmd.exe window is ever spawned.
$pywPath = Join-Path $ProjectRoot "launch.pyw"
if (-not (Test-Path -LiteralPath $pywPath)) {
    Write-Error "launch.pyw not found at '$pywPath'. This script must live at the project root."
    exit 1
}

# 2. Resolve the silent Python interpreter.  Prefer the bundled
#    pythonw.exe (no console attached).  Fall back to plain
#    "pythonw" on PATH; the .lnk will still not flash a terminal
#    because pythonw.exe is a GUI subsystem binary.  If neither is
#    available, fall back to "python.exe launch.pyw" which DOES
#    flash a terminal but at least keeps the app working.
$pythonwExe = $null
$candidatePaths = @(
    # Prefer the project's own venv first -- the system Python often
    # has globally-pinned packages (e.g. numpy from a stray upgrade)
    # that do not satisfy this project's requirements.txt, which
    # silently breaks model loading. The venv's pythonw.exe always
    # matches what ``pip install -r requirements.txt`` last wrote.
    (Join-Path $ProjectRoot "venv\Scripts\pythonw.exe"),
    (Join-Path $ProjectRoot ".venv\Scripts\pythonw.exe"),
    (Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\pythonw.exe"),
    (Join-Path $env:LOCALAPPDATA "Programs\Python\Python311\pythonw.exe"),
    (Join-Path $env:LOCALAPPDATA "Programs\Python\Python310\pythonw.exe")
)
foreach ($p in $candidatePaths) {
    if ($p -and (Test-Path -LiteralPath $p)) {
        $pythonwExe = $p
        break
    }
}
if (-not $pythonwExe) {
    $cmd = Get-Command "pythonw" -ErrorAction SilentlyContinue
    if ($cmd) {
        $pythonwExe = $cmd.Source
    }
}
$usePythonFallback = $false
if (-not $pythonwExe) {
    $cmd = Get-Command "python" -ErrorAction SilentlyContinue
    if ($cmd) {
        $pythonwExe = $cmd.Source
        $usePythonFallback = $true
        Write-Step "WARNING: pythonw.exe not found; using python.exe (may flash a terminal)."
    } else {
        Write-Error "No Python interpreter found on PATH. Install Python 3.10+ first."
        exit 1
    }
}
Write-Step "Using Python interpreter: $pythonwExe (silent: $(-not $usePythonFallback))"

# 3. Helper to (re)create one .lnk at $destination.  Returns $true
#    on success, $false on failure (and logs the error).
function New-LaunchShortcut {
    param(
        [Parameter(Mandatory)] [string] $DestinationDir,
        [Parameter(Mandatory)] [string] $DestinationName,
        [Parameter(Mandatory)] [string] $Target,
        [Parameter(Mandatory)] [string] $Arguments
    )
    if (-not (Test-Path -LiteralPath $DestinationDir)) {
        Write-Warning "Destination folder not found: $DestinationDir"
        return $false
    }
    $lnkPath = Join-Path $DestinationDir $DestinationName
    if (Test-Path -LiteralPath $lnkPath) {
        Write-Step "Removing existing shortcut: $lnkPath"
        try {
            Remove-Item -LiteralPath $lnkPath -Force
        } catch {
            Write-Warning "Could not delete old shortcut: $_"
        }
    }
    $shell = $null
    try {
        $shell = New-Object -ComObject WScript.Shell
    } catch {
        Write-Error "WScript.Shell is unavailable on this system: $_"
        return $false
    }
    try {
        $shortcut = $shell.CreateShortcut($lnkPath)
        $shortcut.TargetPath = $Target
        $shortcut.Arguments = $Arguments
        $shortcut.WorkingDirectory = $ProjectRoot
        # Prefer the project's bundled icon so the shortcut looks
        # like a proper application (with the SRS artwork) instead
        # of inheriting the generic Python icon from pythonw.exe. If
        # the bundled .ico is missing we fall back to the pythonw.exe
        # resource so we never save an iconless shortcut.
        $srsIcon = Join-Path $ProjectRoot "assets\srs.ico"
        if (Test-Path -LiteralPath $srsIcon) {
            $shortcut.IconLocation = $srsIcon
            Write-Step "Using bundled icon: $srsIcon"
        } else {
            $shortcut.IconLocation = "$Target,0"
            Write-Step "Bundled icon not found; using executable's icon."
        }
        $shortcut.Description = "Launch VoxNote"
        # WindowStyle 1 = Normal.  With pythonw.exe as the target
        # there is no console to hide, but setting Normal avoids a
        # minimized-window flicker on slower machines.
        $shortcut.WindowStyle = 1
        $shortcut.Save()
    } catch {
        Write-Error "Failed to save shortcut at '$lnkPath': $_"
        return $false
    } finally {
        if ($null -ne $shell) {
            [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($shell)
        }
    }
    if (Test-Path -LiteralPath $lnkPath) {
        Write-Step "Wrote shortcut: $lnkPath"
        return $true
    }
    Write-Error "Shortcut file was not written: $lnkPath"
    return $false
}

# 4. The arguments for pythonw.exe: just the absolute path to
#    launch.pyw.  Quotes are added by WScript.Shell automatically
#    when the path contains spaces, so we pass the raw string.
$argsString = "`"$pywPath`""

# 5. Always (re)create the Desktop shortcut.  Also create the
#    Start Menu one if -CreateInStartMenu was passed.
$desktopDir = [Environment]::GetFolderPath("Desktop")
if (-not $desktopDir -or -not (Test-Path -LiteralPath $desktopDir)) {
    Write-Error "Could not resolve the Desktop folder."
    exit 2
}
$ok = New-LaunchShortcut -DestinationDir $desktopDir -DestinationName $ShortcutName -Target $pythonwExe -Arguments $argsString
if (-not $ok) { exit 3 }

if ($CreateInStartMenu) {
    # Per-user Start Menu Programs folder; writable without elevation and
    # resolved the same way the VoxNote installer/uninstaller resolve it.
    $smDir = [Environment]::GetFolderPath("Programs")
    if ($smDir -and (Test-Path -LiteralPath $smDir)) {
        $ok = New-LaunchShortcut -DestinationDir $smDir -DestinationName $ShortcutName -Target $pythonwExe -Arguments $argsString
        if (-not $ok) { exit 3 }
    } else {
        Write-Warning "Start Menu folder not found; skipping Start Menu shortcut."
    }
}

# 6. Report.
Write-Step "Done. Double-click the VoxNote shortcut to start VoxNote silently."
if (-not $usePythonFallback) {
    Write-Step "Target: $pythonwExe $argsString"
    Write-Step "No terminal window will appear."
}
Write-Step "If the tray icon does not appear, check %LOCALAPPDATA%\speechrecognition\logs\speechrecognition.log."
exit 0