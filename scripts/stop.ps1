$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$pidFile = Join-Path $projectRoot 'data\processes.json'
if (-not (Test-Path -LiteralPath $pidFile)) { Write-Output 'No saved terminal processes.'; exit }
$apiStopped = $false
try {
    $headers=@{Origin='http://127.0.0.1:3000';'X-Terminal-Client'='local'}
    Invoke-RestMethod 'http://127.0.0.1:8000/api/control' -Method Post -ContentType 'application/json' -Headers $headers -Body '{"action":"stop","confirmation":"CONFIRM"}' | Out-Null
    $apiStopped = $true
} catch { Write-Warning 'API unavailable. Processes will stop; check outstanding REAL orders directly in Toss.' }
if ($apiStopped) {
    $safeToStop = $false
    for ($checkIndex=0; $checkIndex -lt 30; $checkIndex++) {
        Start-Sleep -Seconds 1
        try {
            $status = Invoke-RestMethod 'http://127.0.0.1:8000/api/state' -TimeoutSec 2
            $pendingLive = @($status.live.orders | Where-Object { $_ -and $_.status -notin @('FILLED','CANCELLED','REJECTED') })
            if (-not $status.running -and -not $status.live.armed -and $pendingLive.Count -eq 0) { $safeToStop = $true; break }
        } catch { Write-Warning 'Cannot confirm broker cancellation yet.' }
    }
    if (-not $safeToStop) { throw 'Shutdown paused: live orders may remain pending. Check them in Toss and resolve before stopping the worker.' }
}
$saved=Get-Content -LiteralPath $pidFile -Raw | ConvertFrom-Json
foreach ($item in $saved) {
    $process=Get-CimInstance Win32_Process -Filter "ProcessId=$($item.id)" -ErrorAction SilentlyContinue
    if ($process -and $process.ExecutablePath -eq $item.executable -and ($process.CommandLine -like '*backend.app*' -or $process.CommandLine -like "*$projectRoot*")) {
        # Python venv launchers can own a child interpreter on Windows.
        # Kill only this verified project process and its descendants.
        & taskkill.exe /PID $item.id /T /F | Out-Null
    }
}
Write-Output 'Terminal processes stopped. Database and audit records preserved.'
