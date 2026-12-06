param(
    [switch]$EnableDemoOrders,
    [switch]$DashboardOnly,
    [switch]$EngineOnly
)
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

$py = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (!(Test-Path $py)) { $py = "python" }

New-Item -ItemType Directory -Force -Path (Join-Path $PSScriptRoot "logs") | Out-Null

# Verificar configuracion antes de iniciar
$port = & $py -c "from nanoliquidity.config import load_config; c=load_config('config.json'); print(c['dashboard']['port'])"
if ($LASTEXITCODE -ne 0) { throw "Configuracion invalida en config.json" }

if (-not $EngineOnly) {
    $listening = Get-NetTCPConnection -LocalPort ([int]$port) -State Listen -ErrorAction SilentlyContinue
    if (-not $listening) {
        Write-Host "Iniciando Dashboard NanoLiquidity en http://127.0.0.1:$port ..." -ForegroundColor Cyan
        $dashProc = Start-Process -FilePath $py -ArgumentList "-m nanoliquidity.dashboard_api --config config.json" -WorkingDirectory $PSScriptRoot -PassThru -WindowStyle Minimized
        $dashProc.Id | Out-File (Join-Path $PSScriptRoot "data\dashboard.pid") -Encoding ascii
        Start-Sleep -Seconds 2
    } else {
        Write-Host "Dashboard ya activo en http://127.0.0.1:$port"
    }
}

if (-not $DashboardOnly) {
    $engineArgs = "-m nanoliquidity.engine --config config.json"
    if ($EnableDemoOrders) {
        Write-Host "ADVERTENCIA: Iniciando motor con autorizacion explicita DEMO_ORDERS en Pepperstone DEMO." -ForegroundColor Yellow
        $engineArgs += " --enable-demo-orders"
    } else {
        Write-Host "Iniciando motor en modo seguro MONITOR_ONLY (observacion y auditoria, sin envio de ordenes)..." -ForegroundColor Green
    }
    $engProc = Start-Process -FilePath $py -ArgumentList $engineArgs -WorkingDirectory $PSScriptRoot -PassThru -WindowStyle Minimized
    $engProc.Id | Out-File (Join-Path $PSScriptRoot "data\engine.pid") -Encoding ascii
    Write-Host "Motor iniciado (PID $($engProc.Id)). El dashboard y el motor operan de forma independiente."
}
