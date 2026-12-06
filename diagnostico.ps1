$ErrorActionPreference = 'Continue'
Set-Location $PSScriptRoot

$py = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (!(Test-Path $py)) { $py = "python" }

Write-Host "=== Diagnostico Integral NanoLiquidity V1.0 ===" -ForegroundColor Cyan
Write-Host "Python: $(& $py --version)"
Write-Host "Git: $(git --version)"

Write-Host "`n[1/4] Validando configuracion y base de datos..."
& $py -c "from nanoliquidity.config import load_config; from nanoliquidity.db import Database; c=load_config('config.json'); db=Database(c['db_path']); print('Modo:', c['operational_mode'], '| Puerto:', c['dashboard']['port']); print('Estado motor DB:', db.query_one('SELECT status, account_key, heartbeat_utc FROM engine_state WHERE id=1'))"

Write-Host "`n[2/4] Verificando terminal MetaTrader 5 (solo lectura)..."
& $py -c "from nanoliquidity.mt5_gateway import RealMT5Gateway; gw=RealMT5Gateway(); ok=gw.initialize(); print('MT5 init:', ok); print('Cuenta:', gw.validate_account('Pepperstone', True, True, True, False) if ok else gw.last_error()); gw.shutdown()"

Write-Host "`n[3/4] Verificando calendario economico..."
& $py -c "from nanoliquidity.config import load_config; from nanoliquidity.db import Database; from nanoliquidity.calendar_service import EconomicCalendarService; c=load_config('config.json'); db=Database(c['db_path']); cal=EconomicCalendarService(db,c); print(cal.refresh())"

Write-Host "`n[4/4] Ejecutando pruebas automatizadas (pytest)..."
& $py -m pytest -q
