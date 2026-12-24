param(
    [string]$Config = ""
)

$ErrorActionPreference = "SilentlyContinue"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PidFile = Join-Path $RepoRoot "logs\guard.pid"
$CfgPath = if ([string]::IsNullOrWhiteSpace($Config)) { Join-Path $RepoRoot "config.local.yaml" } else { $Config }

$TargetPorts = New-Object System.Collections.Generic.List[int]
if (Test-Path $CfgPath) {
    $cfgRaw = Get-Content -Raw -Encoding UTF8 $CfgPath
    if ($cfgRaw -match '(?m)^\s*listen_port\s*:\s*(\d+)') {
        $TargetPorts.Add([int]$Matches[1])
    }
    if ($cfgRaw -match '(?m)^\s*upstream_url\s*:\s*[''"]?https?://(?:127\.0\.0\.1|localhost):(\d+)') {
        $TargetPorts.Add([int]$Matches[1])
    }
}
if ($TargetPorts.Count -eq 0) {
    $TargetPorts.Add(8765)
    $TargetPorts.Add(8766)
}
$UniquePorts = $TargetPorts | Select-Object -Unique

$stopped = @()

if (Test-Path $PidFile) {
    $raw = (Get-Content -Raw $PidFile).Trim()
    if ($raw -match '^\d+$') {
        $p = Get-Process -Id ([int]$raw) -ErrorAction SilentlyContinue
        if ($p) {
            & taskkill /F /T /PID $p.Id | Out-Null
            $stopped += "win-mcp-guard($($p.Id))"
        }
    }
    Remove-Item -Force $PidFile -ErrorAction SilentlyContinue
}

# Catch any stray python/pythonw process running win_mcp_guard
Get-CimInstance Win32_Process -Filter "Name LIKE 'python%'" | ForEach-Object {
    if ($_.CommandLine -like "*win_mcp_guard*") {
        & taskkill /F /T /PID $_.ProcessId | Out-Null
        $stopped += "$($_.Name)($($_.ProcessId))"
    }
}

foreach ($port in $UniquePorts) {
    $conns = Get-NetTCPConnection -LocalAddress "127.0.0.1" -LocalPort $port -State Listen -ErrorAction SilentlyContinue
    foreach ($c in $conns) {
        $owPid = $c.OwningProcess
        if ($owPid -gt 0) {
            & taskkill /F /T /PID $owPid | Out-Null
            $stopped += "port:$port(pid:$owPid)"
        }
    }
}

Get-CimInstance Win32_Process -Filter "Name = 'cloudflared.exe'" | ForEach-Object {
    if ($_.CommandLine -like "*local-shell-mcp*" -or $_.CommandLine -like "*win-mcp-guard*" -or $_.CommandLine -like "*cloudflared-config*" -or $_.CommandLine -like "*trycloudflare*") {
        & taskkill /F /T /PID $_.ProcessId | Out-Null
        $stopped += "cloudflared($($_.ProcessId))"
    }
}

if ($stopped.Count -gt 0) {
    Write-Host "[WinMCP Guard] Stopped: $($stopped -join ', ')" -ForegroundColor Yellow
} else {
    Write-Host "[WinMCP Guard] No running guard / upstream / tunnel processes found." -ForegroundColor Gray
}