# Changelog

## [1.0.0] - 2026-12-06

### Agregado
- Arquitectura independiente en `C:\NanoLabs\NanoLiquidity` con SQLite WAL y migraciones versionadas.
- Integración profesional con MetaTrader 5 (`RealMT5Gateway`) con verificación obligatoria de cuenta Pepperstone DEMO USD en modo Hedge y bloqueo de instancia única.
- Manejo dinámico de zonas horarias IANA (`UTC`, `America/Argentina/Buenos_Aires`, `America/New_York`, `Europe/London`, `Asia/Tokyo`) con cálculo verificado del desfase horario del servidor Pepperstone.
- Detección determinista de pivotes 2+2 sin repintado, estructura H1, sesiones estratégicas, PDH/PDL por jornada operativa y consolidación a 1 tick.
- Motor A (`LiquidityHunterEngine`) compartido por `GOLD_LIQUIDITY_TREND` (V1) y `GOLD_LIQUIDITY_FREE` (V2).
- Motor B (`NasdaqORBEngine`) para `NASDAQ_OPENING_RANGE` (V3) con rango `09:30–09:45 NY` y retesteo obligatorio hasta `11:00 NY`.
- Gestión de riesgo estricta con objetivo real más cercano, RR neto >= 4R, presupuesto diario atómico (corte 00:00 ART), prioridad alternada V1/V2 y cierre semanal obligatorio por instrumento.
- Servicio de calendario económico real (Faireconomy JSON + adaptador opcional MQL5 `NanoLiquidityCalendarExporter.mq5`) con validación de vigencia y cobertura.
- Dashboard independiente en FastAPI + WebSocket + Lightweight Charts + diseño oficial NanoLabs (`login-nanolabs` y Theme 2 en tema claro con letras negras y 7 paletas corporativas).
- Suite de 18 pruebas automatizadas (`pytest`), scripts PowerShell (`instalar.ps1`, `iniciar.ps1`, `detener.ps1`, `diagnostico.ps1`) y documentación técnica completa.

## [1.1.0-backtest] - 2026-12-06

### Agregado (Ampliación Obligatoria: Backtesting con Motor Único)
- **Motor Único Unificado**: `NanoLiquidityEngine` ejecutándose indistintamente en `MONITOR_ONLY`, `DEMO_ORDERS` y `BACKTEST` mediante inyección de `Clock` (`RealClock` / `VirtualClock`), prohibiendo en tiempo de inicialización usar `BACKTEST` contra `RealMT5Gateway` o `RealClock`.
- **Almacén y Descargador Histórico (`nanoliquidity/history_downloader.py`)**: Descarga incremental en Parquet con manifiesto SQLite WAL, detección de huecos, especificaciones, `75,594` eventos del calendario económico USD (`2014–2026`), velas `H1/M15/M5` (`2014–2026`), `M1` (`2024–2026`) y `59.15M` ticks Bid/Ask reales (`2026-08-28` → `2026-12-04`).
- **Broker Virtual (`nanoliquidity/virtual_broker.py`)**: Compatible con `MT5Gateway`, ejecución tick a tick Bid/Ask, latencia, slippage, gaps más allá del SL, rollover swap 17:00 NY (3x miércoles/viernes), certificación `VERIFIED` / `UNVERIFIABLE` y checkpoints serializables.
- **Orquestador de Backtesting (`nanoliquidity/backtest.py`)**: Replay cronológico sin fuga futura, calentamiento sin órdenes en `MONITOR_ONLY`, pausa/reanudación/cancelación persistente con checkpoints, clasificación de días válidos (incluyendo días sin operaciones) vs días excluidos, desglose mensual/modalidad/símbolo/sesión, reconstrucción gráfica por operación y exportación CSV/JSON.
- **Auditoría de Paridad (`nanoliquidity/parity.py`)**: Grabación de ciclos reales (`ParityRecorder`) y verificación determinista de 0 diferencias contra `VirtualBrokerGateway` (`verify_trace_parity`), más hashes SHA-256 de módulos estratégicos.
- **UI y API de Backtesting**: Nueva sección `"Backtesting"` en el dashboard (`static/js/app.js`, `static/js/charts.js`) y endpoints `/api/backtest/*` protegidos con sesión + CSRF.
- **Suite de pruebas ampliada**: `23 passed` verificando seguridad, broker virtual, descargador, aislamiento de DB, checkpoints pausa/reanudación, paridad estratégica estricta y rutas API/UI.

## [1.1.1-charts-visual] - 2026-12-06

### Corregido y Agregado (Módulo Gráfico y Auditoría Visual de Operaciones)
- **Causa raíz gráficos en blanco**: Corregida referencia 404 en `static/index.html` (`/static/vendor/lightweight-charts.standalone.production.js` -> `/static/vendor/lightweight-charts.js`, Lightweight Charts `v4.2.1`) y favicon; agregado `get_cached_coverage()` en `history_downloader.py` para lectura inmediata (<5 ms) desde `manifest.sqlite3` y `_resolve_run_files()` en `backtest.py` para cargar `report.json` / `run.sqlite3` independientemente del directorio de trabajo (`CWD`).
- **Gráfico en tiempo real**: Respaldo al almacén Parquet local ante mercado cerrado o MT5 desconectado, indicador explícito de mercado cerrado/abierto con última vela en horario ART, auto-actualización en vivo cada 10s, cambio reactivo de símbolo/temporalidad/modalidad y overlays completos (`PDH/PDL`, sesiones `ASIA/LONDRES/NUEVA_YORK`, `Opening Range`, pivotes `2+2`, setups y `ResizeObserver`).
- **Reconstrucción histórica y rectángulos riesgo/beneficio**: Primitiva nativa `TradeBoxesPrimitive` en `static/js/charts.js` para dibujar cuadros de Riesgo y Beneficio, anotaciones registradas reales (`Barrido`, `Recuperación`, `MSS`/`Ruptura ORB`, `Retesteo`, `Gatillo M1`, `Entrada`, `SL`, `TP`, `Salida`), auditoría explícita `"No disponible"` cuando un dato no existe, y navegación **← Anterior / Siguiente →** entre operaciones.
- **Exportación PNG (`M15` y `M1`) y Auditoría Visual ZIP (`nanoliquidity/chart_export.py`)**: Botón `"Descargar imagen"` por operación generando PNG `M15` y `M1` (1800×1075 px en tema claro con letras negras y cuadros de riesgo/beneficio) y botón `"Exportar auditoría visual (ZIP)"` estructurado por modalidad y operación sin re-ejecutar backtests.
- **Verificación visual real en Chrome (`158.0.8127.108` CDP)**: Comprobado `XAUUSD`, `NAS100`, cambios `M1/M5/M15/H1`, curvas Equity/DD, replay `BUY`/`SELL` (`#10045` y `#10001`), `34` PNGs en el ZIP visual y `0` errores JS/HTTP.
