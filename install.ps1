# install.ps1
# VoxNote Windows setup helper (source tree, portable zip and setup exe).
#
# Creates/updates $ProjectRoot\venv, installs dependencies, optionally
# downloads the core models, creates a Desktop (and optionally Start Menu)
# shortcut, and registers an uninstall entry under HKCU.
#
# Compatible with Windows PowerShell 5.1 and PowerShell 7+.
#
# Examples:
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Portable
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Cpu -SkipModels
#
# Exit codes:
#   0  setup completed (warnings such as a failed model download do not fail)
#   1  a fatal setup step failed

[CmdletBinding()]
param(
    [string]$ProjectRoot = $PSScriptRoot,
    [string]$Python = "",
    [switch]$Cpu,
    [switch]$SkipModels,
    [switch]$SkipDeps,
    [switch]$SkipShortcut,
    [switch]$StartMenu,
    [switch]$Portable,
    [switch]$NoPause
)

$ErrorActionPreference = "Stop"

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

function Wait-IfInteractive {
    if ($NoPause) { return }
    try {
        if (-not [Environment]::UserInteractive) { return }
        if ([Console]::IsInputRedirected) { return }
        Write-Host ""
        [void](Read-Host "Press Enter to close")
    } catch {
        # Non-interactive host: nothing to wait for.
    }
}

# ---------------------------------------------------------------------------
# 1. Resolve and validate the project root.
# ---------------------------------------------------------------------------
if ([string]::IsNullOrWhiteSpace($ProjectRoot)) { $ProjectRoot = $PSScriptRoot }
if ([string]::IsNullOrWhiteSpace($ProjectRoot)) {
    try { $ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path } catch { }
}
$root = Resolve-FullPath $ProjectRoot
if ([string]::IsNullOrWhiteSpace($root) -or -not (Test-Path -LiteralPath $root -PathType Container)) {
    Write-Fail "Project root not found: $ProjectRoot"
}

$launchPath = Join-Path $root "launch.pyw"
$reqTxt = Join-Path $root "requirements.txt"
$reqApi = Join-Path $root "requirements-api.txt"
$initPath = Join-Path $root "src\__init__.py"

foreach ($required in @($launchPath, $reqTxt, $initPath)) {
    if (-not (Test-Path -LiteralPath $required -PathType Leaf)) {
        Write-Fail "Missing required file: $required. Run install.bat from a VoxNote source or portable folder."
    }
}

Write-Host ""
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host " VoxNote Installer" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "Install folder: $root"
Write-Host ""

# ---------------------------------------------------------------------------
# 2. Locate a supported Python (3.10, 3.11 or 3.12; prefer 3.12).
# ---------------------------------------------------------------------------
function Get-PythonVersionInfo {
    param(
        [string]$FilePath,
        [string[]]$PrefixArgs = @()
    )
    $code = "import sys; print('%d.%d' % sys.version_info[:2])"
    $invokeArgs = @()
    if ($PrefixArgs) { $invokeArgs += $PrefixArgs }
    $invokeArgs += @("-c", $code)
    $output = $null
    try {
        $global:LASTEXITCODE = 0
        $output = & $FilePath @invokeArgs 2>$null
    } catch {
        return $null
    }
    if ($global:LASTEXITCODE -ne 0) { return $null }
    $text = ""
    if ($null -ne $output) {
        $text = ($output | Out-String).Trim()
    }
    if ($text -notmatch '^(\d+)\.(\d+)$') { return $null }
    return @{
        Major = [int]$Matches[1]
        Minor = [int]$Matches[2]
        Version = $text
    }
}

function Add-PythonCandidate {
    param(
        [System.Collections.ArrayList]$List,
        [string]$Label,
        [string]$FilePath,
        [string[]]$PrefixArgs = @()
    )
    if ([string]::IsNullOrWhiteSpace($FilePath)) { return }
    if ($FilePath -match '(?i)\\WindowsApps\\') {
        Write-Step "Skipping Windows Store Python alias: $FilePath"
        return
    }
    [void]$List.Add(@{
        Label  = $Label
        File   = $FilePath
        Prefix = $PrefixArgs
    })
}

function New-PythonCandidateList {
    $list = New-Object System.Collections.ArrayList

    # Explicit -Python argument first.
    if (-not [string]::IsNullOrWhiteSpace($Python)) {
        $pyArg = $Python.Trim().Trim('"')
        if ($pyArg -match '[\\/]' -or (Test-Path -LiteralPath $pyArg -PathType Leaf)) {
            if (Test-Path -LiteralPath $pyArg -PathType Leaf) {
                Add-PythonCandidate -List $list -Label "-Python ($pyArg)" -FilePath (Resolve-FullPath $pyArg)
            } else {
                Write-Step "Skipping -Python value '$pyArg': file not found."
            }
        } else {
            $cmds = @(Get-Command $pyArg -All -ErrorAction SilentlyContinue)
            if ($cmds.Count -gt 0 -and $cmds[0].Source) {
                Add-PythonCandidate -List $list -Label "-Python ($pyArg)" -FilePath $cmds[0].Source
            } else {
                Write-Step "Skipping -Python value '$pyArg': command not found."
            }
        }
    }

    # Existing project virtual environment.
    $venvCandidate = Join-Path $root "venv\Scripts\python.exe"
    if (Test-Path -LiteralPath $venvCandidate -PathType Leaf) {
        Add-PythonCandidate -List $list -Label "project venv" -FilePath $venvCandidate
    }

    # Windows py launcher, newest supported version first.
    $pyLauncher = $null
    foreach ($cmd in @(Get-Command "py" -All -ErrorAction SilentlyContinue)) {
        if ($cmd.Source -and $cmd.Source -notmatch '(?i)\\WindowsApps\\') {
            $pyLauncher = $cmd.Source
            break
        }
    }
    if ($pyLauncher) {
        foreach ($ver in @("3.12", "3.11", "3.10")) {
            Add-PythonCandidate -List $list -Label "py -$ver" -FilePath $pyLauncher -PrefixArgs @("-$ver")
        }
    }

    # python on PATH (skip the Microsoft Store alias stub).
    $pathPython = $null
    $pathPythonCmds = @(Get-Command "python" -All -ErrorAction SilentlyContinue)
    foreach ($cmd in $pathPythonCmds) {
        if ($cmd.Source -and $cmd.Source -notmatch '(?i)\\WindowsApps\\') {
            $pathPython = $cmd.Source
            break
        }
    }
    if ($pathPython) {
        Add-PythonCandidate -List $list -Label "python on PATH" -FilePath $pathPython
    } elseif ($pathPythonCmds.Count -gt 0 -and $pathPythonCmds[0].Source) {
        Add-PythonCandidate -List $list -Label "python on PATH" -FilePath $pathPythonCmds[0].Source
    }

    # Per-user Python installs.
    if ($env:LOCALAPPDATA) {
        foreach ($ver in @("312", "311", "310")) {
            $candidate = Join-Path $env:LOCALAPPDATA "Programs\Python\Python$ver\python.exe"
            if (Test-Path -LiteralPath $candidate -PathType Leaf) {
                Add-PythonCandidate -List $list -Label "LocalAppData Python$ver" -FilePath $candidate
            }
        }
    }

    # All-users Python installs.
    if ($env:ProgramFiles) {
        foreach ($ver in @("312", "311", "310")) {
            $candidate = Join-Path $env:ProgramFiles "Python$ver\python.exe"
            if (Test-Path -LiteralPath $candidate -PathType Leaf) {
                Add-PythonCandidate -List $list -Label "Program Files Python$ver" -FilePath $candidate
            }
        }
    }

    return $list
}

function Find-SupportedPython {
    param([System.Collections.ArrayList]$Candidates)
    $allowed = @("3.10", "3.11", "3.12")
    foreach ($candidate in $Candidates) {
        $info = Get-PythonVersionInfo -FilePath $candidate.File -PrefixArgs $candidate.Prefix
        if ($null -eq $info) {
            Write-Step "Skipping $($candidate.Label): not a usable Python interpreter."
            continue
        }
        if ($allowed -contains $info.Version) {
            return @{
                Label   = $candidate.Label
                File    = $candidate.File
                Prefix  = $candidate.Prefix
                Version = $info.Version
            }
        }
        Write-Step "Skipping $($candidate.Label) (Python $($info.Version); VoxNote needs Python 3.10-3.12)."
    }
    return $null
}

function Install-Python312 {
    $wingetCmd = Get-Command "winget" -ErrorAction SilentlyContinue
    if ($wingetCmd) {
        Write-Step "No supported Python found. Trying winget to install Python 3.12..."
        try {
            $global:LASTEXITCODE = 0
            & $wingetCmd.Source install -e --id Python.Python.3.12 --scope user --silent --accept-package-agreements --accept-source-agreements | Out-Host
            Write-Step "winget finished with exit code $global:LASTEXITCODE."
        } catch {
            Write-Warn "winget could not install Python 3.12: $_"
        }
        $fresh = New-PythonCandidateList
        $found = Find-SupportedPython -Candidates $fresh
        if ($null -ne $found) { return $found }
        Write-Warn "Python 3.12 still not detected after winget; falling back to the python.org installer."
    }

    Write-Step "Downloading Python 3.12.10 installer from python.org..."
    $installer = Join-Path $env:TEMP "python-3.12.10-amd64.exe"
    $oldProgress = $ProgressPreference
    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        $ProgressPreference = "SilentlyContinue"
        Invoke-WebRequest -Uri "https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.exe" -OutFile $installer -UseBasicParsing
    } catch {
        Write-Warn "Could not download the Python 3.12.10 installer: $_"
        return $null
    } finally {
        $ProgressPreference = $oldProgress
    }

    try {
        Write-Step "Running the Python 3.12.10 installer (per-user, silent)..."
        $proc = Start-Process -FilePath $installer -ArgumentList '/quiet','InstallAllUsers=0','PrependPath=1','Include_test=0','Include_launcher=1','Include_pip=1' -Wait -PassThru
        Write-Step "Python installer finished with exit code $($proc.ExitCode)."
    } catch {
        Write-Warn "The Python 3.12.10 installer failed to run: $_"
        return $null
    }

    # Re-detect from known locations and the py launcher (this process PATH
    # is not refreshed automatically by the installer).
    $fresh = New-PythonCandidateList
    return (Find-SupportedPython -Candidates $fresh)
}

$pyInfo = Find-SupportedPython -Candidates (New-PythonCandidateList)
if ($null -eq $pyInfo) {
    $pyInfo = Install-Python312
}
if ($null -eq $pyInfo) {
    Write-Fail "Python 3.10-3.12 is required but could not be found or installed. Install Python 3.12 from https://www.python.org/downloads/ and re-run install.bat."
}
Write-Ok "Using Python $($pyInfo.Version) ($($pyInfo.Label)): $($pyInfo.File)"

# ---------------------------------------------------------------------------
# 3. Create the project virtual environment if needed.
# ---------------------------------------------------------------------------
$venvDir = Join-Path $root "venv"
$venvPy = Join-Path $venvDir "Scripts\python.exe"
if (-not (Test-Path -LiteralPath $venvPy -PathType Leaf)) {
    Write-Step "Creating virtual environment at $venvDir ..."
    $venvArgs = @()
    if ($pyInfo.Prefix) { $venvArgs += $pyInfo.Prefix }
    $venvArgs += @("-m", "venv", $venvDir)
    $global:LASTEXITCODE = 0
    try {
        & $pyInfo.File @venvArgs
    } catch {
        Write-Fail "Could not create the virtual environment: $_"
    }
    if ($global:LASTEXITCODE -ne 0) {
        Write-Fail "Could not create the virtual environment (exit code $global:LASTEXITCODE)."
    }
    if (-not (Test-Path -LiteralPath $venvPy -PathType Leaf)) {
        Write-Fail "Virtual environment was created but python.exe was not found at $venvPy."
    }
    Write-Ok "Virtual environment created: $venvDir"
} else {
    Write-Step "Using existing virtual environment: $venvDir"
}

# ---------------------------------------------------------------------------
# 4. Install dependencies.
# ---------------------------------------------------------------------------
function Invoke-VenvPip {
    param(
        [string]$VenvPython,
        [string[]]$PipArgs,
        [string]$Description
    )
    $global:LASTEXITCODE = 0
    try {
        & $VenvPython -m pip @PipArgs
    } catch {
        Write-Fail "pip failed while ${Description}: $_"
    }
    if ($global:LASTEXITCODE -ne 0) {
        Write-Fail "pip failed while ${Description} (exit code $global:LASTEXITCODE). Check your internet connection and retry install.bat."
    }
}

if (-not $SkipDeps) {
    Write-Step "Upgrading pip..."
    Invoke-VenvPip -VenvPython $venvPy -PipArgs @("install", "--upgrade", "pip", "--disable-pip-version-check") -Description "upgrading pip"

    $hasNvidia = $null -ne (Get-Command "nvidia-smi" -ErrorAction SilentlyContinue)
    if ($Cpu) {
        Write-Step "CPU mode requested (-Cpu): skipping CUDA PyTorch install."
    } elseif ($hasNvidia) {
        Write-Step "NVIDIA GPU detected - installing CUDA-enabled PyTorch (cu124) first..."
        Invoke-VenvPip -VenvPython $venvPy -PipArgs @("install", "torch", "torchaudio", "--index-url", "https://download.pytorch.org/whl/cu124") -Description "installing CUDA PyTorch"
    } else {
        Write-Step "No NVIDIA GPU detected - PyTorch will be installed from requirements.txt."
    }

    if (-not (Test-Path -LiteralPath $reqApi -PathType Leaf)) {
        Write-Fail "Missing required file: $reqApi"
    }
    Write-Step "Installing Python dependencies (this can take several minutes)..."
    Invoke-VenvPip -VenvPython $venvPy -PipArgs @("install", "-r", $reqTxt, "-r", $reqApi) -Description "installing requirements"
    Write-Ok "Python dependencies installed."
} else {
    Write-Step "Skipping dependency installation (-SkipDeps)."
}

# ---------------------------------------------------------------------------
# 5. Download core models (non-fatal) and check ffmpeg.
# ---------------------------------------------------------------------------
if (-not $SkipModels) {
    $downloadScript = Join-Path $root "scripts\download_models.py"
    if (-not (Test-Path -LiteralPath $downloadScript -PathType Leaf)) {
        Write-Warn "Model downloader not found at $downloadScript; skipping model download. Models will download on first use."
    } else {
        Write-Step "Downloading core models (moonshine, parakeet; about 1.7 GB)..."
        $modelArgs = @($downloadScript, "--models", "moonshine", "parakeet")
        if ($Cpu) { $modelArgs += "--cpu-only" }
        $modelExit = 0
        $pushed = $false
        try {
            Push-Location -LiteralPath $root
            $pushed = $true
            $global:LASTEXITCODE = 0
            & $venvPy @modelArgs
            $modelExit = $global:LASTEXITCODE
        } catch {
            $modelExit = 1
        } finally {
            if ($pushed) { Pop-Location }
        }
        if ($modelExit -ne 0) {
            Write-Host ""
            Write-Warn "Model download did not complete (exit code $modelExit). Continuing anyway."
            Write-Host "[VoxNote] Retry later with one of:" -ForegroundColor Yellow
            Write-Host "  download_models.bat" -ForegroundColor Yellow
            Write-Host "  venv\Scripts\python.exe scripts\download_models.py --models moonshine parakeet" -ForegroundColor Yellow
            Write-Host "[VoxNote] VoxNote also downloads core models automatically on first use." -ForegroundColor Yellow
            Write-Host ""
        } else {
            Write-Ok "Core models downloaded."
        }
    }
} else {
    Write-Step "Skipping model download (-SkipModels). Models will download on first use."
}

if ($null -eq (Get-Command "ffmpeg" -ErrorAction SilentlyContinue)) {
    Write-Warn "ffmpeg was not found on PATH; video and MP3 containers need it for transcription."
}

# ---------------------------------------------------------------------------
# 6. Shortcut (non-fatal).
# ---------------------------------------------------------------------------
$shortcutResult = "skipped"
$shortcutPath = ""
if (-not $SkipShortcut) {
    $fixShortcut = Join-Path $root "fix-shortcut.ps1"
    $shortcutOk = $false
    $shortcutErr = $null
    if (-not (Test-Path -LiteralPath $fixShortcut -PathType Leaf)) {
        $shortcutErr = "fix-shortcut.ps1 not found at $fixShortcut"
    } else {
        Write-Step "Creating Desktop shortcut (VoxNote.lnk)..."
        $scArgs = @{ ProjectRoot = $root; ShortcutName = "VoxNote.lnk" }
        if ($StartMenu) { $scArgs["CreateInStartMenu"] = $true }
        try {
            $global:LASTEXITCODE = 0
            & $fixShortcut @scArgs
            $scExit = $global:LASTEXITCODE
            if ($scExit -eq 0) {
                $shortcutOk = $true
            } else {
                $shortcutErr = "fix-shortcut.ps1 exited with code $scExit"
            }
        } catch {
            $shortcutErr = "$_"
        }
    }
    if ($shortcutOk) {
        $shortcutResult = "created"
        $desktopDir = [Environment]::GetFolderPath("Desktop")
        if ($desktopDir) { $shortcutPath = Join-Path $desktopDir "VoxNote.lnk" }
        Write-Ok "Created shortcut: $shortcutPath"
    } else {
        $shortcutResult = "failed"
        Write-Warn "Could not create shortcut: $shortcutErr"
        Write-Warn "VoxNote is still usable via start.bat or launch.pyw; re-run fix-shortcut.ps1 later if you want a shortcut."
    }
} else {
    Write-Step "Skipping shortcut creation (-SkipShortcut)."
}

# ---------------------------------------------------------------------------
# 7. Install marker + per-user uninstall registry entry (unless -Portable).
# ---------------------------------------------------------------------------
function Get-VoxNoteVersion {
    $initFile = Join-Path $root "src\__init__.py"
    if (Test-Path -LiteralPath $initFile -PathType Leaf) {
        try {
            $text = Get-Content -LiteralPath $initFile -Raw
            if ($text -match '(?m)^\s*__version__\s*=\s*["'']([^"'']+)["'']') {
                return $Matches[1].Trim()
            }
        } catch { }
    }
    return "1.0.0"
}

$uninstallRegistered = $false
if (-not $Portable) {
    $version = Get-VoxNoteVersion
    $markerPath = Join-Path $root ".voxnote-install"
    try {
        Set-Content -LiteralPath $markerPath -Value "installed" -Encoding ASCII
        Write-Step "Wrote install marker: $markerPath"
    } catch {
        Write-Warn "Could not write install marker at ${markerPath}: $_"
    }

    try {
        $uninstallKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\VoxNote"
        if (-not (Test-Path -Path $uninstallKey)) {
            New-Item -Path $uninstallKey -Force | Out-Null
        }
        $uninstallScript = Join-Path $root "uninstall.ps1"
        $iconPath = Join-Path $root "assets\srs.ico"
        $uninstallCmd = 'powershell -NoProfile -ExecutionPolicy Bypass -File "' + $uninstallScript + '" -ProjectRoot "' + $root + '" -RemoveFiles'
        New-ItemProperty -Path $uninstallKey -Name "DisplayName" -PropertyType String -Value "VoxNote" -Force | Out-Null
        New-ItemProperty -Path $uninstallKey -Name "DisplayVersion" -PropertyType String -Value $version -Force | Out-Null
        New-ItemProperty -Path $uninstallKey -Name "Publisher" -PropertyType String -Value "Rosti-dev" -Force | Out-Null
        New-ItemProperty -Path $uninstallKey -Name "InstallLocation" -PropertyType String -Value $root -Force | Out-Null
        New-ItemProperty -Path $uninstallKey -Name "DisplayIcon" -PropertyType String -Value $iconPath -Force | Out-Null
        New-ItemProperty -Path $uninstallKey -Name "UninstallString" -PropertyType String -Value $uninstallCmd -Force | Out-Null
        New-ItemProperty -Path $uninstallKey -Name "QuietUninstallString" -PropertyType String -Value ($uninstallCmd + " -Yes") -Force | Out-Null
        New-ItemProperty -Path $uninstallKey -Name "NoModify" -PropertyType DWord -Value 1 -Force | Out-Null
        New-ItemProperty -Path $uninstallKey -Name "NoRepair" -PropertyType DWord -Value 1 -Force | Out-Null
        $uninstallRegistered = $true
        Write-Step "Registered uninstall entry: HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall\VoxNote"
    } catch {
        Write-Warn "Could not register the uninstall entry: $_"
    }
} else {
    Write-Step "Portable mode: skipping install marker and uninstall registry entry."
}

# ---------------------------------------------------------------------------
# 8. Summary.
# ---------------------------------------------------------------------------
Write-Host ""
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host " VoxNote setup complete" -ForegroundColor Green
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "Install folder : $root"
if ($Portable) {
    Write-Host "Install mode   : portable"
} elseif ($uninstallRegistered) {
    Write-Host "Uninstall      : Settings > Apps > VoxNote, or run uninstall.ps1"
} else {
    Write-Host "Uninstall      : run uninstall.ps1 -RemoveFiles"
}
if ($shortcutResult -eq "created") {
    Write-Host "Shortcut       : $shortcutPath"
    if ($StartMenu) {
        Write-Host "                 plus Start Menu Programs\VoxNote.lnk"
    }
} elseif ($shortcutResult -eq "failed") {
    Write-Host "Shortcut       : not created (see warning above)"
} else {
    Write-Host "Shortcut       : skipped"
}
Write-Host ""
Write-Host "How to launch VoxNote:"
Write-Host "  - Run start.bat in $root"
Write-Host "  - Or run launch.pyw with pythonw.exe"
if ($shortcutResult -eq "created") {
    Write-Host "  - Or double-click the VoxNote.lnk shortcut"
}
if ($Portable) {
    Write-Host ""
    Write-Host "Portable mode - no uninstall entry or install marker was written." -ForegroundColor Yellow
}
Write-Host ""

Wait-IfInteractive
exit 0
