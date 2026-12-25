param(
    [switch]$Minimized,
    [string]$Config = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PyW = Join-Path $RepoRoot ".venv\Scripts\pythonw.exe"
$Py = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$CfgPath = if ([string]::IsNullOrWhiteSpace($Config)) { Join-Path $RepoRoot "config.local.yaml" } else { $Config }

if (-not (Test-Path $Py)) {
    throw "Virtual environment not found at $Py. Run pip install -e . first."
}
if (-not (Test-Path $CfgPath)) {
    throw "Config file not found: $CfgPath (run win-mcp-guard init first)."
}

& (Join-Path $PSScriptRoot "Stop-WinMCPGuard.ps1") -Config $CfgPath | Out-Null

# Read configured server.listen_port from YAML (fallback 8765)
$ListenPort = 8765
try {
    $cfgRaw = Get-Content -Raw -Encoding UTF8 $CfgPath
    if ($cfgRaw -match '(?m)^\s*listen_port\s*:\s*(\d+)') {
        $ListenPort = [int]$Matches[1]
    }
} catch {}

$LogsDir = Join-Path $RepoRoot "logs"
New-Item -ItemType Directory -Force -Path $LogsDir | Out-Null
$CrashLog = Join-Path $LogsDir "tray_crash.log"
Remove-Item -Force $CrashLog -ErrorAction SilentlyContinue

$QuotedCfg = '"' + ($CfgPath -replace '"', '\"') + '"'
$ArgsList = @("-m", "win_mcp_guard.cli", "tray", "--config", $QuotedCfg)
if ($Minimized) {
    $ArgsList += "--minimized"
}

$Launcher = if (Test-Path $PyW) { $PyW } else { $Py }
Write-Host "[WinMCP Guard] Launching Standalone MCP Bridge + System Tray Guardian (port $ListenPort)..." -ForegroundColor Cyan
$proc = Start-Process -FilePath $Launcher `
    -ArgumentList $ArgsList `
    -WorkingDirectory $RepoRoot `
    -PassThru

Set-Content -Path (Join-Path $LogsDir "guard.pid") -Value $proc.Id -Encoding Ascii

# Wait for local /healthz (bypassing Windows system proxy!)
$ready = $false
$deadline = (Get-Date).AddSeconds(12)
while ((Get-Date) -lt $deadline) {
    if ($proc.HasExited) { break }
    try {
        $req = [System.Net.WebRequest]::Create("http://127.0.0.1:$ListenPort/healthz")
        $req.Proxy = [System.Net.GlobalProxySelection]::GetEmptyWebProxy()
        $req.Timeout = 1500
        $resp = $req.GetResponse()
        $code = [int]$resp.StatusCode
        $resp.Close()
        if ($code -eq 200) { $ready = $true; break }
    } catch {}
    Start-Sleep -Milliseconds 300
}

if (-not $ready) {
    Write-Host "[WinMCP Guard] Failed to confirm /healthz within 12s!" -ForegroundColor Red
    if (Test-Path $CrashLog) {
        Get-Content $CrashLog -Raw | Write-Host -ForegroundColor Yellow
    }
    exit 1
}

Write-Host "[WinMCP Guard] Ready! (PID: $($proc.Id)) - Cyan star tray icon & Console are now active." -ForegroundColor Green
