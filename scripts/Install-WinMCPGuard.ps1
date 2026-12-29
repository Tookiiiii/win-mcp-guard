param(
    [ValidateSet("", "office", "all", "minimal")]
    [string]$Profile = "",
    [string]$InstallDir = "",
    [switch]$NoShortcut,
    [switch]$NoLaunch,
    [switch]$SkipWinget,
    [switch]$NonInteractive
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
            Write-Ok "已自动继承 Windows 系统代理: $proxyUrl（无需开启 TUN）"
        }
    } catch {}
}

function Test-Python311([string]$ExePath, [string[]]$PrefixArgs = @()) {
    if ([string]::IsNullOrWhiteSpace($ExePath)) { return $null }
    if ($ExePath -like "*WindowsApps*") { return $null }
    try {
        $args = @()
        if ($PrefixArgs.Count -gt 0) { $args += $PrefixArgs }
        $args += @("-c", "import sys; print(sys.executable); raise SystemExit(0 if sys.version_info >= (3, 11) else 1)")
        $oldEap = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            $out = & $ExePath @args 2>$null
        } finally {
            $ErrorActionPreference = $oldEap
        }
        if ($LASTEXITCODE -eq 0 -and $out) {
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
    if ($SkipWinget) { return $false }
    return [bool](Get-Command winget -ErrorAction SilentlyContinue)
}

function Install-WingetPackage([string]$Id, [string]$Label, [string[]]$ExtraArgs = @()) {
    Write-Host "    正在通过 winget 安装 $Label ($Id)..." -ForegroundColor DarkCyan
    $wgArgs = @("install", "--id", $Id, "-e", "--accept-package-agreements", "--accept-source-agreements") + $ExtraArgs
    & winget @wgArgs
    $code = $LASTEXITCODE
    Refresh-SessionPath
    return ($code -eq 0)
}

function Resolve-RepoRoot {
    # Case 1: Running inside an already cloned / extracted repository
    if (-not [string]::IsNullOrWhiteSpace($PSScriptRoot)) {
        $candidate = Join-Path $PSScriptRoot ".."
        if (Test-Path (Join-Path $candidate "pyproject.toml")) {
            return (Resolve-Path $candidate).Path
        }
    }

    # Case 2: Running standalone (e.g. via irm ... | iex)
    $defaultDir = if (-not [string]::IsNullOrWhiteSpace($InstallDir)) {
        $InstallDir
    } else {
        Join-Path $env:USERPROFILE "win-mcp-guard"
    }

    if (-not $NonInteractive -and [string]::IsNullOrWhiteSpace($InstallDir)) {
        Write-Host ""
        $ans = Read-Host "请输入安装目录（直接回车默认: $defaultDir）"
        if (-not [string]::IsNullOrWhiteSpace($ans)) {
            $defaultDir = $ans.Trim().Trim('"')
        }
    }

    if (Test-Path (Join-Path $defaultDir "pyproject.toml")) {
        Write-Ok "检测到已存在项目目录: $defaultDir"
        if ((Test-Path (Join-Path $defaultDir ".git")) -and (Get-Command git -ErrorAction SilentlyContinue)) {
            Write-Host "    尝试同步最新源码 (git pull --ff-only)..." -ForegroundColor DarkCyan
            $oldEap = $ErrorActionPreference
            $ErrorActionPreference = "Continue"
            try {
                Push-Location $defaultDir
                & git pull --ff-only 2>$null | Out-Null
            } catch {} finally {
                Pop-Location
                $ErrorActionPreference = $oldEap
            }
        }
        return (Resolve-Path $defaultDir).Path
    }

    New-Item -ItemType Directory -Force -Path $defaultDir | Out-Null
    $gitCmd = Get-Command git -ErrorAction SilentlyContinue
    if ($gitCmd) {
        Write-Host "    正在使用 Git 克隆 WinMCP Guard 到 $defaultDir ..." -ForegroundColor DarkCyan
        & git clone "https://github.com/Tookiiiii/win-mcp-guard.git" $defaultDir
        if ($LASTEXITCODE -eq 0 -and (Test-Path (Join-Path $defaultDir "pyproject.toml"))) {
            Write-Ok "源码克隆完成"
            return (Resolve-Path $defaultDir).Path
        }
        Write-Warn "Git 克隆未成功，自动切换为 ZIP 源码包下载..."
    }

    $zipUrl = "https://github.com/Tookiiiii/win-mcp-guard/archive/refs/heads/main.zip"
    $tmpZip = Join-Path ([IO.Path]::GetTempPath()) ("win-mcp-guard-" + [Guid]::NewGuid().ToString("N") + ".zip")
    $tmpDir = Join-Path ([IO.Path]::GetTempPath()) ("win-mcp-guard-" + [Guid]::NewGuid().ToString("N"))
    try {
        Write-Host "    正在下载源码压缩包 ($zipUrl)..." -ForegroundColor DarkCyan
        Invoke-WebRequest -Uri $zipUrl -OutFile $tmpZip -UseBasicParsing
        Expand-Archive -Path $tmpZip -DestinationPath $tmpDir -Force
        $inner = Get-ChildItem -Path $tmpDir -Directory | Select-Object -First 1
        if (-not $inner) {
            throw "下载的压缩包结构异常"
        }
        Copy-Item -Path (Join-Path $inner.FullName "*") -Destination $defaultDir -Recurse -Force
        Write-Ok "源码解压完成: $defaultDir"
        return (Resolve-Path $defaultDir).Path
    } finally {
        Remove-Item -Force $tmpZip -ErrorAction SilentlyContinue
        Remove-Item -Recurse -Force $tmpDir -ErrorAction SilentlyContinue
    }
}

# ==================== Main Wizard ====================
Write-Host ""
Write-Host "=========================================================" -ForegroundColor Cyan
Write-Host "   WinMCP Guard 一键安装向导 (Windows 10 / 11)" -ForegroundColor Cyan
Write-Host "   让官方 Gemini 网页端 / 桌面端秒变高速本地办公助手" -ForegroundColor DarkCyan
Write-Host "=========================================================" -ForegroundColor Cyan

Import-WindowsSystemProxy

# 1. Choose install profile
if ([string]::IsNullOrWhiteSpace($Profile)) {
    if ($NonInteractive) {
        $Profile = "office"
    } else {
        Write-Host ""
        Write-Host "请选择安装档位：" -ForegroundColor White
        Write-Host "  [1] 极速办公版（推荐，约 30 秒装完：Office/PDF 解析 + 桌面操控 + 性能加速，跳过 ~200MB 浏览器）" -ForegroundColor Green
        Write-Host "  [2] 全功能版  （含 Playwright 隔离浏览器，额外下载 ~200MB Chromium）" -ForegroundColor Gray
        Write-Host "  [3] 最小核心版（仅基础文件/Shell/隧道能力，体积最小）" -ForegroundColor DarkGray
        $choice = Read-Host "输入数字 [1/2/3]（默认 1）"
        switch ($choice.Trim()) {
            "2" { $Profile = "all" }
            "3" { $Profile = "minimal" }
            default { $Profile = "office" }
        }
    }
}
Write-Ok "已选择安装档位: $Profile"

# 2. Resolve repository directory
Write-Step "1/6 定位项目目录"
$RepoRoot = Resolve-RepoRoot
Write-Ok "项目目录: $RepoRoot"

# 3. Ensure Python 3.11+
Write-Step "2/6 检查 Python 3.11+"
$PyExe = Find-Python311
if (-not $PyExe) {
    Write-Warn "未检测到 Python 3.11+（已自动跳过微软商店空壳）"
    if (Has-Winget) {
        $ok = Install-WingetPackage -Id "Python.Python.3.12" -Label "Python 3.12" -ExtraArgs @("--scope", "user")
        if ($ok) { $PyExe = Find-Python311 }
    }
}
if (-not $PyExe) {
    Write-Err "请先手动安装 Python 3.11+（勾选 Add Python to PATH）：https://www.python.org/downloads/"
    exit 1
}
$oldEap = $ErrorActionPreference
$ErrorActionPreference = "Continue"
$pyVer = (& $PyExe --version 2>&1)
$ErrorActionPreference = $oldEap
Write-Ok "已就绪: $pyVer ($PyExe)"

# 4. Ensure cloudflared (+ optional boost tools)
Write-Step "3/6 检查 Cloudflare Tunnel (cloudflared) 与可选加速工具"
$CfExe = Find-Cloudflared
if (-not $CfExe) {
    Write-Warn "未检测到 cloudflared（用于安全映射本机到 HTTPS 供 Gemini 连接）"
    if (Has-Winget) {
        if (Install-WingetPackage -Id "Cloudflare.cloudflared" -Label "cloudflared") {
            $CfExe = Find-Cloudflared
        }
    }
}
if ($CfExe) {
    Write-Ok "cloudflared 已就绪: $CfExe"
} else {
    Write-Warn "暂未安装 cloudflared；你稍后可运行: winget install --id Cloudflare.cloudflared -e"
}

$hasRg = [bool](Get-Command rg -ErrorAction SilentlyContinue)
$hasEverything = [bool](
    (Get-Command es -ErrorAction SilentlyContinue) -or
    (Test-Path "C:\Program Files\Everything\Everything.exe") -or
    (Test-Path "C:\Program Files (x86)\Everything\Everything.exe")
)
if ((-not $hasRg -or -not $hasEverything) -and (Has-Winget) -and (-not $NonInteractive)) {
    $missing = @()
    if (-not $hasEverything) { $missing += "Everything（全盘毫秒搜索）" }
    if (-not $hasRg) { $missing += "ripgrep（代码极速检索）" }
    $boostAns = Read-Host ("    可选加速包缺失: " + ($missing -join "、") + "，是否顺手安装？[Y/n]")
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
Write-Step "4/6 创建独立虚拟环境并安装依赖（$Profile）"
$VenvDir = Join-Path $RepoRoot ".venv"
$VenvPy = Join-Path $VenvDir "Scripts\python.exe"
if (-not (Test-Path $VenvPy)) {
    & $PyExe -m venv $VenvDir
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $VenvPy)) {
        Write-Err "创建虚拟环境失败，请检查 Python 安装是否完整。"
        exit 1
    }
    Write-Ok "已创建虚拟环境: $VenvDir"
} else {
    Write-Ok "复用现有虚拟环境: $VenvDir"
}

$InstallSpec = switch ($Profile) {
    "all"     { ".[all]" }
    "office"  { ".[office]" }
    default   { "." }
}

Push-Location $RepoRoot
try {
    $oldEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $uvCmd = Get-Command uv -ErrorAction SilentlyContinue
        if ($uvCmd) {
            Write-Host "    检测到 uv，启用极速安装 ($InstallSpec)..." -ForegroundColor DarkCyan
            & $uvCmd.Source pip install --python $VenvPy -e $InstallSpec
            if ($LASTEXITCODE -ne 0) {
                Write-Warn "uv 安装遇到问题，自动回退到标准 pip..."
                & $VenvPy -m pip install -e $InstallSpec
            }
        } else {
            Write-Host "    正在通过 pip 安装依赖 ($InstallSpec)..." -ForegroundColor DarkCyan
            & $VenvPy -m pip install -U pip --disable-pip-version-check 2>$null | Out-Null
            & $VenvPy -m pip install -e $InstallSpec
        }
        $installRc = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $oldEap
    }
    if ($installRc -ne 0) {
        Write-Err "依赖安装失败！若因网络超时，请开启代理后重试本脚本。"
        exit 1
    }
    Write-Ok "Python 依赖安装完成"

    if ($Profile -eq "all") {
        Write-Host "    正在下载 Playwright Chromium 浏览器内核..." -ForegroundColor DarkCyan
        $oldEap2 = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            & $VenvPy -m playwright install chromium
            $pwRc = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $oldEap2
        }
        if ($pwRc -ne 0) {
            Write-Warn "Playwright Chromium 下载失败（不影响核心与办公功能，稍后可手动运行 .\.venv\Scripts\playwright install chromium）"
        } else {
            Write-Ok "Playwright Chromium 已就绪"
        }
    }
} finally {
    Pop-Location
}

# 6. Initialize local config + Desktop shortcut
Write-Step "5/6 初始化本地安全配置与工作区"
$CfgPath = Join-Path $RepoRoot "config.local.yaml"
& $VenvPy -m win_mcp_guard.cli init --dir $RepoRoot
if ($LASTEXITCODE -ne 0) {
    Write-Err "win-mcp-guard init 初始化失败。"
    exit 1
}
Write-Ok "本地私有配置已就绪（已有配置会自动保留，不会覆盖）"

Write-Step "6/6 创建桌面快捷方式并收尾"
if (-not $NoShortcut) {
    try {
        $desktop = [Environment]::GetFolderPath("Desktop")
        $lnkPath = Join-Path $desktop "WinMCP Guard.lnk"
        $wsh = New-Object -ComObject WScript.Shell
        $sc = $wsh.CreateShortcut($lnkPath)
        $sc.TargetPath = Join-Path $RepoRoot "启动WinMCPGuard.cmd"
        $sc.WorkingDirectory = $RepoRoot
        $sc.WindowStyle = 7
        $sc.Description = "Launch WinMCP Guard Local Console & MCP Bridge"
        $sc.Save()
        Write-Ok "已创建桌面快捷方式: $lnkPath"
    } catch {
        Write-Warn "创建桌面快捷方式失败（可随时直接双击项目目录中的 启动WinMCPGuard.cmd）"
    }
} else {
    Write-Ok "已跳过桌面快捷方式 (-NoShortcut)"
}

Write-Host ""
Write-Host "=========================================================" -ForegroundColor Green
Write-Host "   WinMCP Guard 安装完成！" -ForegroundColor Green
Write-Host "   项目目录 : $RepoRoot" -ForegroundColor White
Write-Host "   安装档位 : $Profile" -ForegroundColor White
Write-Host "   启动方式 : 双击桌面 [WinMCP Guard] 或 启动WinMCPGuard.cmd" -ForegroundColor White
if (-not $CfExe) {
    Write-Host "   [重要提醒] 未检测到 cloudflared！请先运行: winget install --id Cloudflare.cloudflared -e" -ForegroundColor Yellow
    Write-Host "              否则公网隧道无法建立，控制台会提示公网隧道未就绪。" -ForegroundColor Yellow
}
Write-Host "=========================================================" -ForegroundColor Green
Write-Host ""

if (-not $NoLaunch -and -not $NonInteractive) {
    $runNow = Read-Host "现在立即启动 WinMCP Guard 控制台吗？[Y/n]"
    if ([string]::IsNullOrWhiteSpace($runNow) -or $runNow.Trim().ToLower() -eq "y") {
        & (Join-Path $RepoRoot "scripts\Start-WinMCPGuard.ps1") -Config $CfgPath
    }
}
