param(
    [string]$Username = "operador",
    [string]$Password = ""
)
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

Write-Host "=== Instalador NanoLiquidity V1.0 ===" -ForegroundColor Cyan

# 1. Crear entorno virtual aislado dentro de C:\NanoLabs\NanoLiquidity\.venv
if (!(Test-Path ".venv\Scripts\python.exe")) {
    Write-Host "Creando entorno virtual .venv..."
    python -m venv .venv
}

$py = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
$pip = Join-Path $PSScriptRoot ".venv\Scripts\pip.exe"

Write-Host "Instalando dependencias fijadas desde requirements.txt..."
& $pip install --upgrade pip
& $pip install -r requirements.txt

# 2. Verificar configuracion y crear directorios de datos/logs
New-Item -ItemType Directory -Force -Path (Join-Path $PSScriptRoot "data"), (Join-Path $PSScriptRoot "logs") | Out-Null
if (!(Test-Path "config.json")) {
    Copy-Item "config.example.json" "config.json"
}

& $py -c "from nanoliquidity.config import load_config; from nanoliquidity.db import Database; c = load_config('config.json'); Database(c['db_path']); print('Base de datos SQLite WAL y configuracion validadas correctamente.')"

# 3. Configurar usuario inicial si se paso -Password
if ($Password -ne "") {
    & $py -m nanoliquidity.auth_cli set-user --username $Username --password $Password
} else {
    Write-Host "Nota: Al abrir el dashboard por primera vez podra crear su usuario y contrasena local." -ForegroundColor Yellow
}

# 4. Ejecutar pruebas automatizadas
Write-Host "Ejecutando suite de pruebas..."
& $py -m pytest -q
if ($LASTEXITCODE -ne 0) { throw "Las pruebas automatizadas fallaron." }

Write-Host "Instalacion completada. Modo operativo inicial: MONITOR_ONLY (sin envio de ordenes)." -ForegroundColor Green
