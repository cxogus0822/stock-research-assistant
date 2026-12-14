$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $projectRoot
$pythonPath = Join-Path $projectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $pythonPath)) { throw 'Run scripts\setup.ps1 first.' }
if (-not (Test-Path 'frontend\dist\index.html')) { throw 'Run npm run build in frontend first.' }
New-Item -ItemType Directory -Force data | Out-Null
$ports = @(3000,8000,18764)
foreach ($port in $ports) {
    $check = Get-NetTCPConnection -LocalPort $port -ErrorAction SilentlyContinue | Where-Object { $_.State -in @('Listen','Bound') }
    if ($check) { throw "Port $port is in use. Check the existing terminal before starting another." }
}
$processes = @()
try {
    $engine = Start-Process -FilePath $pythonPath -ArgumentList @('-u','-m','backend.app.engine') -WorkingDirectory $projectRoot -WindowStyle Hidden -RedirectStandardOutput 'data\engine.log' -RedirectStandardError 'data\engine-error.log' -PassThru
    $processes += @{name='engine';id=$engine.Id;executable=$pythonPath}
    $api = Start-Process -FilePath $pythonPath -ArgumentList @('-m','uvicorn','backend.app.main:app','--host','127.0.0.1','--port','8000') -WorkingDirectory $projectRoot -WindowStyle Hidden -RedirectStandardOutput 'data\api.log' -RedirectStandardError 'data\api-error.log' -PassThru
    $processes += @{name='api';id=$api.Id;executable=$pythonPath}
    $nodePath = (Get-Command node.exe).Source
    $vitePath = Join-Path $projectRoot 'frontend\node_modules\vite\bin\vite.js'
    $ui = Start-Process -FilePath $nodePath -ArgumentList @('"'+$vitePath+'"','preview','--host','127.0.0.1','--port','3000','--strictPort') -WorkingDirectory (Join-Path $projectRoot 'frontend') -WindowStyle Hidden -RedirectStandardOutput (Join-Path $projectRoot 'data\ui.log') -RedirectStandardError (Join-Path $projectRoot 'data\ui-error.log') -PassThru
    $processes += @{name='ui';id=$ui.Id;executable=$nodePath}
    $processes | ConvertTo-Json | Set-Content -Encoding utf8 'data\processes.json'
    $healthy = $false
    $lastHealthError = 'Services did not become ready.'
    for ($i=0; $i -lt 30; $i++) {
        Start-Sleep -Milliseconds 500
        try {
            $status = Invoke-RestMethod 'http://127.0.0.1:8000/api/state' -TimeoutSec 2
            $page = Invoke-WebRequest 'http://127.0.0.1:3000' -UseBasicParsing -TimeoutSec 2
            if ($status.ready -and $status.engine_online -and $page.StatusCode -eq 200) { $healthy=$true; break }
        } catch { $lastHealthError = $_.Exception.Message }
    }
    if (-not $healthy) { throw "Startup health check failed: $lastHealthError Inspect data\*-error.log." }
    Write-Output 'SOXL terminal is running: http://127.0.0.1:3000 (live starts disarmed; explicit review required)'
    Write-Output 'Stop with: .\scripts\stop.ps1'
} catch {
    foreach ($item in $processes) { & taskkill.exe /PID $item.id /T /F 2>$null | Out-Null }
    throw
}
