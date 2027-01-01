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
        $pidVal = [int]$raw
        $procInfo = Get-CimInstance Win32_Process -Filter "ProcessId = $pidVal" -ErrorAction SilentlyContinue
        if ($procInfo -and $procInfo.Name -like "python*" -and $procInfo.CommandLine -like "*win_mcp_guard*") {
            & taskkill /F /T /PID $pidVal | Out-Null
            $stopped += "win-mcp-guard($pidVal)"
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
    $cl = [string]$_.CommandLine
    $matchesGuard = (
        $cl -like "*local-shell-mcp*" -or
        $cl -like "*win-mcp-guard*" -or
        $cl -like "*cloudflared-config*" -or
        $cl -like "*quick_tunnel_config.yml*" -or
        $cl -like "*trycloudflare*"
    )
    if (-not $matchesGuard) {
        foreach ($port in $UniquePorts) {
            if ($cl -like "*--url*127.0.0.1:$port*" -or $cl -like "*--url*localhost:$port*") {
                $matchesGuard = $true
                break
            }
        }
    }
    if ($matchesGuard) {
        & taskkill /F /T /PID $_.ProcessId | Out-Null
        $stopped += "cloudflared($($_.ProcessId))"
    }
}

if ($stopped.Count -gt 0) {
    Write-Host "[WinMCP Guard] Stopped: $($stopped -join ', ')" -ForegroundColor Yellow
} else {
    Write-Host "[WinMCP Guard] No running guard / upstream / tunnel processes found." -ForegroundColor Gray
}