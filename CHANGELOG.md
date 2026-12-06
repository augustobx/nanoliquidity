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
