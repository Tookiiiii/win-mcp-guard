param(
    [Alias("Profile")]
    [ValidateSet("", "office", "all", "minimal")]
    [string]$InstallProfile = "",
    [string]$InstallDir = "",
    [switch]$NoShortcut,
    [switch]$NoLaunch,
    [switch]$SkipWinget,
    [switch]$NonInteractive
)

$isFileCall = -not [string]::IsNullOrWhiteSpace($MyInvocation.MyCommand.Path)
$callerScriptRoot = $PSScriptRoot

$rc = & {
    param(
        [string]$SelectedProfile,
        [string]$TargetDir,
        [bool]$SkipShortcut,
        [bool]$SkipLaunch,
        [bool]$DisableWinget,
        [bool]$QuietMode,
        [string]$ScriptRootDir
    )

    $ErrorActionPreference = "Stop"

    try {
        [Console]::InputEncoding = [System.Text.Encoding]::UTF8
        [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
    } catch {}

    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 -bor [Net.ServicePointManager]::SecurityProtocol
    } catch {}

    function Write-Step([string]$Msg) {
        Write-Host ""
        Write-Host "==> $Msg" -ForegroundColor Cyan
    }

    function Write-Ok([string]$Msg) {
        Write-Host "    [OK] $Msg" -ForegroundColor Green
    }

    function Write-Warn([string]$Msg) {
        Write-Host "    [!] $Msg" -ForegroundColor Yellow
    }

    function Write-Err([string]$Msg) {
        Write-Host "    [X] $Msg" -ForegroundColor Red
    }

    function Invoke-Native([string]$ExePath, [string[]]$ArgList = @()) {
        $oldEap = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            & $ExePath @ArgList
            return [int]$LASTEXITCODE
        } finally {
            $ErrorActionPreference = $oldEap
        }
    }

    function Refresh-SessionPath {
        $machinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
        $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
        $parts = @()
        if ($machinePath) { $parts += $machinePath.TrimEnd(";") }
        if ($userPath) { $parts += $userPath.TrimEnd(";") }
        if ($parts.Count -gt 0) {
            $env:Path = ($parts -join ";")
        }
    }

    function Import-WindowsSystemProxy {
        if ($env:HTTPS_PROXY -or $env:HTTP_PROXY) {
            return
        }
        try {
            $reg = Get-ItemProperty -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings" -ErrorAction Stop
            if ($reg.ProxyEnable -ne 1 -or [string]::IsNullOrWhiteSpace($reg.ProxyServer)) {
                return
            }
            $raw = [string]$reg.ProxyServer
            $proxyUrl = ""
            if ($raw -match "=") {
                foreach ($pair in ($raw -split ";")) {
                    if ($pair -match "^https=(.+)$") { $proxyUrl = $Matches[1].Trim(); break }
                }
                if (-not $proxyUrl) {
                    foreach ($pair in ($raw -split ";")) {
                        if ($pair -match "^http=(.+)$") { $proxyUrl = $Matches[1].Trim(); break }
                    }
                }
            } else {
                $proxyUrl = $raw.Trim()
            }
            if ($proxyUrl) {
                if ($proxyUrl -notmatch "^[a-zA-Z]+://") {
                    $proxyUrl = "http://$proxyUrl"
                }
                $env:HTTP_PROXY = $proxyUrl
                $env:HTTPS_PROXY = $proxyUrl
                Write-Ok "Detected Windows system proxy: $proxyUrl (no TUN required)"
            }
        } catch {}
    }

    function Test-Python311([string]$ExePath, [string[]]$PrefixArgs = @()) {
        if ([string]::IsNullOrWhiteSpace($ExePath)) { return $null }
        if ($ExePath -like "*WindowsApps*") { return $null }
        try {
            $pyArgs = @()
            if ($PrefixArgs.Count -gt 0) { $pyArgs += $PrefixArgs }
            $pyArgs += @("-c", "import sys; print(sys.executable); raise SystemExit(0 if sys.version_info >= (3, 11) else 1)")
            $oldEap = $ErrorActionPreference
            $ErrorActionPreference = "Continue"
            try {
                $out = & $ExePath @pyArgs 2>$null
                $rcLocal = [int]$LASTEXITCODE
            } finally {
                $ErrorActionPreference = $oldEap
            }
            if ($rcLocal -eq 0 -and $out) {
                $resolved = ($out | Select-Object -Last 1).Trim()
                if ($resolved -and (Test-Path $resolved) -and ($resolved -notlike "*WindowsApps*")) {
                    return $resolved
                }
            }
        } catch {}
        return $null
    }

    function Find-Python311 {
        $cmdPy = Get-Command python -ErrorAction SilentlyContinue
        if ($cmdPy) {
            $hit = Test-Python311 $cmdPy.Source
            if ($hit) { return $hit }
        }
        $cmdPy3 = Get-Command python3 -ErrorAction SilentlyContinue
        if ($cmdPy3) {
            $hit = Test-Python311 $cmdPy3.Source
            if ($hit) { return $hit }
        }
        $cmdLauncher = Get-Command py -ErrorAction SilentlyContinue
        if ($cmdLauncher) {
            foreach ($verFlag in @("-3.13", "-3.12", "-3.11", "-3")) {
                $hit = Test-Python311 $cmdLauncher.Source @($verFlag)
                if ($hit) { return $hit }
            }
        }
        $searchPatterns = @(
            (Join-Path $env:LOCALAPPDATA "Programs\Python\Python31*\python.exe"),
            "C:\Program Files\Python31*\python.exe",
            (Join-Path $env:USERPROFILE "scoop\apps\python\current\python.exe")
        )
        foreach ($pat in $searchPatterns) {
            $found = Get-ChildItem -Path $pat -ErrorAction SilentlyContinue | Sort-Object FullName -Descending
            foreach ($f in $found) {
                $hit = Test-Python311 $f.FullName
                if ($hit) { return $hit }
            }
        }
        return $null
    }

    function Find-Cloudflared {
        $cmd = Get-Command cloudflared -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source) { return $cmd.Source }
        $candidates = @(
            "C:\Program Files (x86)\cloudflared\cloudflared.exe",
            "C:\Program Files\cloudflared\cloudflared.exe",
            (Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Links\cloudflared.exe"),
            (Join-Path $env:USERPROFILE "scoop\shims\cloudflared.exe"),
            (Join-Path $env:ProgramData "chocolatey\bin\cloudflared.exe")
        )
        foreach ($c in $candidates) {
            if ($c -and (Test-Path $c)) { return $c }
        }
        $wgPkgs = Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Packages"
        if (Test-Path $wgPkgs) {
            $hit = Get-ChildItem -Path $wgPkgs -Directory -Filter "Cloudflare.cloudflared*" -ErrorAction SilentlyContinue |
                ForEach-Object { Get-ChildItem -Path $_.FullName -Recurse -Filter "cloudflared.exe" -File -ErrorAction SilentlyContinue } |
                Select-Object -First 1
            if ($hit) { return $hit.FullName }
        }
        return $null
    }

    function Has-Winget {
        if ($DisableWinget) { return $false }
        return [bool](Get-Command winget -ErrorAction SilentlyContinue)
    }

    function Install-WingetPackage([string]$Id, [string]$Label, [string[]]$ExtraArgs = @()) {
        Write-Host "    Installing $Label ($Id) via winget..." -ForegroundColor DarkCyan
        $wgArgs = @("install", "--id", $Id, "-e", "--accept-package-agreements", "--accept-source-agreements") + $ExtraArgs
        $code = Invoke-Native "winget" $wgArgs
        Refresh-SessionPath
        return ($code -eq 0)
    }

    function Resolve-RepoRoot {
        # Case 1: Running inside an already cloned / extracted repository
        if (-not [string]::IsNullOrWhiteSpace($ScriptRootDir)) {
            $candidate = Join-Path $ScriptRootDir ".."
            if (Test-Path (Join-Path $candidate "pyproject.toml")) {
                return (Resolve-Path $candidate).Path
            }
        }

        # Case 2: Running standalone (e.g. via irm ... | iex)
        $defaultDir = if (-not [string]::IsNullOrWhiteSpace($TargetDir)) {
            $TargetDir
        } else {
            Join-Path $env:USERPROFILE "win-mcp-guard"
        }

        if (-not $QuietMode -and [string]::IsNullOrWhiteSpace($TargetDir)) {
            Write-Host ""
            $ans = Read-Host "Install directory (press Enter for default: $defaultDir)"
            if (-not [string]::IsNullOrWhiteSpace($ans)) {
                $defaultDir = $ans.Trim().Trim('"')
            }
        }

        if (Test-Path (Join-Path $defaultDir "pyproject.toml")) {
            Write-Ok "Found existing repository: $defaultDir"
            if ((Test-Path (Join-Path $defaultDir ".git")) -and (Get-Command git -ErrorAction SilentlyContinue)) {
                Write-Host "    Syncing latest code (git pull --ff-only)..." -ForegroundColor DarkCyan
                Push-Location $defaultDir
                try {
                    $oldEap = $ErrorActionPreference
                    $ErrorActionPreference = "Continue"
                    try {
                        & git pull --ff-only 2>$null | Out-Null
                    } finally {
                        $ErrorActionPreference = $oldEap
                    }
                } catch {} finally {
                    Pop-Location
                }
            }
            return (Resolve-Path $defaultDir).Path
        }

        $existedBefore = Test-Path $defaultDir
        $gitCmd = Get-Command git -ErrorAction SilentlyContinue
        if ($gitCmd) {
            Write-Host "    Cloning WinMCP Guard with Git into $defaultDir ..." -ForegroundColor DarkCyan
            if (-not $existedBefore) {
                $parentDir = Split-Path -Parent $defaultDir
                if ($parentDir -and -not (Test-Path $parentDir)) {
                    New-Item -ItemType Directory -Force -Path $parentDir | Out-Null
                }
            }
            $cloneRc = Invoke-Native $gitCmd.Source @("clone", "https://github.com/Tookiiiii/win-mcp-guard.git", $defaultDir)
            if ($cloneRc -eq 0 -and (Test-Path (Join-Path $defaultDir "pyproject.toml"))) {
                Write-Ok "Git clone completed"
                return (Resolve-Path $defaultDir).Path
            }
            Write-Warn "Git clone did not succeed; falling back to GitHub ZIP archive..."
            if (-not $existedBefore -and (Test-Path $defaultDir) -and -not (Test-Path (Join-Path $defaultDir "pyproject.toml"))) {
                Remove-Item -Recurse -Force $defaultDir -ErrorAction SilentlyContinue
            }
        }

        New-Item -ItemType Directory -Force -Path $defaultDir | Out-Null
        $zipUrl = "https://github.com/Tookiiiii/win-mcp-guard/archive/refs/heads/main.zip"
        $tmpZip = Join-Path ([IO.Path]::GetTempPath()) ("win-mcp-guard-" + [Guid]::NewGuid().ToString("N") + ".zip")
        $tmpDir = Join-Path ([IO.Path]::GetTempPath()) ("win-mcp-guard-" + [Guid]::NewGuid().ToString("N"))
        try {
            Write-Host "    Downloading source archive ($zipUrl)..." -ForegroundColor DarkCyan
            Invoke-WebRequest -Uri $zipUrl -OutFile $tmpZip -UseBasicParsing
            Expand-Archive -Path $tmpZip -DestinationPath $tmpDir -Force
            $inner = Get-ChildItem -Path $tmpDir -Directory | Select-Object -First 1
            if (-not $inner) {
                throw "Downloaded ZIP archive has unexpected layout"
            }
            Copy-Item -Path (Join-Path $inner.FullName "*") -Destination $defaultDir -Recurse -Force
            Write-Ok "Source archive extracted to: $defaultDir"
            return (Resolve-Path $defaultDir).Path
        } finally {
            Remove-Item -Force $tmpZip -ErrorAction SilentlyContinue
            Remove-Item -Recurse -Force $tmpDir -ErrorAction SilentlyContinue
        }
    }

    # ==================== Main Wizard ====================
    Write-Host ""
    Write-Host "=========================================================" -ForegroundColor Cyan
    Write-Host "   WinMCP Guard One-Click Installer (Windows 10 / 11)" -ForegroundColor Cyan
    Write-Host "   Local MCP Bridge & Guardian for Official Gemini" -ForegroundColor DarkCyan
    Write-Host "=========================================================" -ForegroundColor Cyan

    Import-WindowsSystemProxy

    # 1. Choose install profile
    if ([string]::IsNullOrWhiteSpace($SelectedProfile)) {
        if ($QuietMode) {
            $SelectedProfile = "office"
        } else {
            Write-Host ""
            Write-Host "Select install edition:" -ForegroundColor White
            Write-Host "  [1] Office Edition (Recommended, ~30s: Office/PDF + UIA + orjson, skips ~200MB browser)" -ForegroundColor Green
            Write-Host "  [2] Full Edition   (Adds isolated Playwright Chromium browser, +~200MB download)" -ForegroundColor Gray
            Write-Host "  [3] Minimal Core   (Core file/Shell/Tunnel tools only, smallest footprint)" -ForegroundColor DarkGray
            $choice = Read-Host "Enter [1/2/3] (default 1)"
            switch ($choice.Trim()) {
                "2" { $SelectedProfile = "all" }
                "3" { $SelectedProfile = "minimal" }
                default { $SelectedProfile = "office" }
            }
        }
    }
    Write-Ok "Selected edition: $SelectedProfile"

    # 2. Resolve repository directory
    Write-Step "1/6 Resolving project directory"
    try {
        $RepoRoot = Resolve-RepoRoot
    } catch {
        Write-Err "Failed to fetch WinMCP Guard source: $($_.Exception.Message)"
        Write-Warn "If GitHub is blocked or slow on your network, enable your proxy and retry."
        return 1
    }
    Write-Ok "Project directory: $RepoRoot"

    # 3. Ensure Python 3.11+
    Write-Step "2/6 Checking Python 3.11+"
    $PyExe = Find-Python311
    if (-not $PyExe) {
        Write-Warn "Python 3.11+ not found (Microsoft Store stub skipped)"
        if (Has-Winget) {
            $ok = Install-WingetPackage -Id "Python.Python.3.12" -Label "Python 3.12" -ExtraArgs @("--scope", "user")
            if ($ok) { $PyExe = Find-Python311 }
        }
    }
    if (-not $PyExe) {
        Write-Err "Please install Python 3.11+ (check 'Add Python to PATH'): https://www.python.org/downloads/"
        return 1
    }
    $oldEapVer = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $pyVer = (& $PyExe --version 2>&1)
    } finally {
        $ErrorActionPreference = $oldEapVer
    }
    Write-Ok "Ready: $pyVer ($PyExe)"

    # 4. Ensure cloudflared (+ optional boost tools)
    Write-Step "3/6 Checking Cloudflare Tunnel (cloudflared) and optional boosters"
    $CfExe = Find-Cloudflared
    if (-not $CfExe) {
        Write-Warn "cloudflared not found (required for HTTPS tunnel to Gemini)"
        if (Has-Winget) {
            if (Install-WingetPackage -Id "Cloudflare.cloudflared" -Label "cloudflared") {
                $CfExe = Find-Cloudflared
            }
        }
    }
    if ($CfExe) {
        Write-Ok "cloudflared ready: $CfExe"
    } else {
        Write-Warn "cloudflared not installed yet; you can install it later via: winget install --id Cloudflare.cloudflared -e"
    }

    $hasRg = [bool](Get-Command rg -ErrorAction SilentlyContinue)
    $hasEverything = [bool](
        (Get-Command es -ErrorAction SilentlyContinue) -or
        (Test-Path "C:\Program Files\Everything\Everything.exe") -or
        (Test-Path "C:\Program Files (x86)\Everything\Everything.exe")
    )
    if ((-not $hasRg -or -not $hasEverything) -and (Has-Winget) -and (-not $QuietMode)) {
        $missing = @()
        if (-not $hasEverything) { $missing += "Everything (instant PC search)" }
        if (-not $hasRg) { $missing += "ripgrep (fast code search)" }
        $boostAns = Read-Host ("    Optional boosters missing: " + ($missing -join ", ") + ". Install now? [Y/n]")
        if ([string]::IsNullOrWhiteSpace($boostAns) -or $boostAns.Trim().ToLower() -eq "y") {
            if (-not $hasEverything) {
                Install-WingetPackage -Id "voidtools.Everything" -Label "Everything" | Out-Null
            }
            if (-not $hasRg) {
                Install-WingetPackage -Id "BurntSushi.ripgrep.MSVC" -Label "ripgrep" | Out-Null
            }
        }
    }

    # 5. Create .venv & install dependencies
    Write-Step "4/6 Creating virtual environment & installing dependencies ($SelectedProfile)"
    $VenvDir = Join-Path $RepoRoot ".venv"
    $VenvPy = Join-Path $VenvDir "Scripts\python.exe"
    if (-not (Test-Path $VenvPy)) {
        $venvRc = Invoke-Native $PyExe @("-m", "venv", $VenvDir)
        if ($venvRc -ne 0 -or -not (Test-Path $VenvPy)) {
            Write-Err "Failed to create virtual environment. Please check your Python installation."
            return 1
        }
        Write-Ok "Created virtual environment: $VenvDir"
    } else {
        Write-Ok "Reusing existing virtual environment: $VenvDir"
    }

    $InstallSpec = switch ($SelectedProfile) {
        "all"     { ".[all]" }
        "office"  { ".[office]" }
        default   { "." }
    }

    Push-Location $RepoRoot
    try {
        $uvCmd = Get-Command uv -ErrorAction SilentlyContinue
        if ($uvCmd) {
            Write-Host "    Using uv for fast install ($InstallSpec)..." -ForegroundColor DarkCyan
            $installRc = Invoke-Native $uvCmd.Source @("pip", "install", "--python", $VenvPy, "-e", $InstallSpec)
            if ($installRc -ne 0) {
                Write-Warn "uv install failed; falling back to pip..."
                $installRc = Invoke-Native $VenvPy @("-m", "pip", "install", "-e", $InstallSpec)
            }
        } else {
            Write-Host "    Installing Python packages via pip ($InstallSpec)..." -ForegroundColor DarkCyan
            $oldEapPip = $ErrorActionPreference
            $ErrorActionPreference = "Continue"
            try {
                & $VenvPy -m pip install -U pip --disable-pip-version-check 2>$null | Out-Null
            } finally {
                $ErrorActionPreference = $oldEapPip
            }
            $installRc = Invoke-Native $VenvPy @("-m", "pip", "install", "-e", $InstallSpec)
        }
        if ($installRc -ne 0) {
            Write-Err "Dependency installation failed. If caused by network timeout, enable your proxy and retry."
            return 1
        }
        Write-Ok "Python dependencies installed"

        if ($SelectedProfile -eq "all") {
            Write-Host "    Downloading Playwright Chromium browser..." -ForegroundColor DarkCyan
            $pwRc = Invoke-Native $VenvPy @("-m", "playwright", "install", "chromium")
            if ($pwRc -ne 0) {
                Write-Warn "Playwright Chromium download failed (core & office tools still work; retry later via .\.venv\Scripts\playwright install chromium)"
            } else {
                Write-Ok "Playwright Chromium ready"
            }
        }
    } finally {
        Pop-Location
    }

    # 6. Initialize local config + Desktop shortcut
    Write-Step "5/6 Initializing local security config & workspace"
    $CfgPath = Join-Path $RepoRoot "config.local.yaml"
    $initRc = Invoke-Native $VenvPy @("-m", "win_mcp_guard.cli", "init", "--dir", $RepoRoot)
    if ($initRc -ne 0) {
        Write-Err "win-mcp-guard init failed."
        return 1
    }
    Write-Ok "Local private config ready (existing config is preserved)"

    Write-Step "6/6 Creating Desktop shortcut & finishing up"
    # Build Chinese launcher filename via Unicode code points to keep this script 100% pure ASCII for irm | iex
    $startCmdName = ([string][char]0x542F) + ([string][char]0x52A8) + "WinMCPGuard.cmd"
    $startCmdPath = Join-Path $RepoRoot $startCmdName
    if (-not (Test-Path $startCmdPath)) {
        $fallbackCmd = Get-ChildItem -Path $RepoRoot -Filter "*WinMCPGuard.cmd" -File -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -like "*WinMCPGuard.cmd" -and $_.Name -notmatch ([string][char]0x5B89) -and $_.Name -notmatch ([string][char]0x505C) } |
            Select-Object -First 1
        if ($fallbackCmd) { $startCmdPath = $fallbackCmd.FullName }
    }

    if (-not $SkipShortcut) {
        try {
            $desktop = [Environment]::GetFolderPath("Desktop")
            $lnkPath = Join-Path $desktop "WinMCP Guard.lnk"
            $wsh = New-Object -ComObject WScript.Shell
            $sc = $wsh.CreateShortcut($lnkPath)
            $sc.TargetPath = $startCmdPath
            $sc.WorkingDirectory = $RepoRoot
            $sc.WindowStyle = 7
            $sc.Description = "Launch WinMCP Guard Local Console & MCP Bridge"
            $sc.Save()
            Write-Ok "Desktop shortcut created: $lnkPath"
        } catch {
            Write-Warn "Could not create Desktop shortcut (you can launch directly from $RepoRoot)"
        }
    } else {
        Write-Ok "Skipped Desktop shortcut (-NoShortcut)"
    }

    Write-Host ""
    Write-Host "=========================================================" -ForegroundColor Green
    Write-Host "   WinMCP Guard installation complete!" -ForegroundColor Green
    Write-Host "   Directory : $RepoRoot" -ForegroundColor White
    Write-Host "   Edition   : $SelectedProfile" -ForegroundColor White
    Write-Host "   Launch    : Double-click Desktop [WinMCP Guard] shortcut" -ForegroundColor White
    if (-not $CfExe) {
        Write-Host "   [NOTE] cloudflared was not detected. Run: winget install --id Cloudflare.cloudflared -e" -ForegroundColor Yellow
        Write-Host "          Otherwise Quick Tunnel cannot allocate a public HTTPS URL." -ForegroundColor Yellow
    }
    Write-Host "=========================================================" -ForegroundColor Green
    Write-Host ""

    if (-not $SkipLaunch -and -not $QuietMode) {
        $runNow = Read-Host "Launch WinMCP Guard Console now? [Y/n]"
        if ([string]::IsNullOrWhiteSpace($runNow) -or $runNow.Trim().ToLower() -eq "y") {
            & (Join-Path $RepoRoot "scripts\Start-WinMCPGuard.ps1") -Config $CfgPath
        }
    }

    return 0
} -SelectedProfile $InstallProfile -TargetDir $InstallDir -SkipShortcut ([bool]$NoShortcut) -SkipLaunch ([bool]$NoLaunch) -DisableWinget ([bool]$SkipWinget) -QuietMode ([bool]$NonInteractive) -ScriptRootDir $callerScriptRoot

if ($isFileCall -and $rc -ne 0) {
    exit $rc
}
