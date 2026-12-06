param(
    [switch]$OnlyDashboard,
    [switch]$OnlyEngine
)
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

function Stop-PidFile($file, $label) {
    if (Test-Path $file) {
        $procId = (Get-Content $file -ErrorAction SilentlyContinue | Select-Object -First 1).Trim()
        if ($procId -match '^\d+$') {
            $p = Get-Process -Id ([int]$procId) -ErrorAction SilentlyContinue
            if ($p) {
                Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
                Write-Host "$label detenido (PID $procId)." -ForegroundColor Yellow
            }
        }
        Remove-Item $file -Force -ErrorAction SilentlyContinue
    }
}

if (-not $OnlyDashboard) {
    Stop-PidFile (Join-Path $PSScriptRoot "data\engine.pid") "Motor NanoLiquidity"
}
if (-not $OnlyEngine) {
    Stop-PidFile (Join-Path $PSScriptRoot "data\dashboard.pid") "Dashboard NanoLiquidity"
}
Write-Host "Operacion de detencion finalizada. Los SL/TP vigentes en MT5 permanecen activos en el servidor del broker." -ForegroundColor Cyan
