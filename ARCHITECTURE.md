# Arquitectura de NanoLiquidity V1.0

## 1. Principios de Diseño

- **Independencia total**: No comparte código en tiempo de ejecución, bases de datos, puertos ni Magic Numbers con `NanoMachineGun` ni con otros bots del entorno.
- **Desacoplamiento Motor / Dashboard**: El motor (`nanoliquidity/engine.py`) y el servidor web (`nanoliquidity/dashboard_api.py`) corren en procesos separados sincronizados a través de SQLite en modo **WAL** (`busy_timeout=5000`, transacciones `BEGIN IMMEDIATE` para operaciones críticas de riesgo y estado).
- **Bloqueo de instancia única**: `SingleInstanceLock` utiliza `msvcrt.locking` sobre `data/engine.lock` para impedir dos instancias simultáneas del motor.
- **Idioma y zonas horarias**:
  - Persistencia interna: **UTC** (`INTEGER` epoch en segundos o ISO-8601 `+00:00`).
  - Visualización en UI y corte diario contable: **`America/Argentina/Buenos_Aires`**.
  - Sesiones estratégicas mediante IANA `zoneinfo`: `Asia/Tokyo`, `Europe/London`, `America/New_York` (manejo automático de horario de verano DST sin desfases fijos).

## 2. Verificación Empírica de Timestamps MT5 (Pepperstone-Demo)

Durante la fase de arquitectura se inspeccionaron barras históricas reales de `NAS100` (`M15`, `M1`, `H1`) y `XAUUSD` (`H1`, `M1`) en la cuenta `Pepperstone-Demo:61646307`:

- **15 de julio de 2026 (EDT, UTC-4)**: El salto de volumen de apertura estadounidense (09:30 NY = 13:30 UTC) aparece en la barra `16:30` del servidor MT5 (+3 horas = `10800s`).
- **28 de octubre de 2026 (entre el cambio DST europeo del 25-oct y el estadounidense del 01-nov)**: Nueva York seguía en EDT (UTC-4, 09:30 NY = 13:30 UTC). La apertura estadounidense aparece en la barra `16:30` del servidor MT5 (+3 horas = `10800s`), confirmando que Pepperstone **NO** sigue el DST europeo sino el estadounidense.
- **4 de diciembre de 2026 (EST, UTC-5)**: La apertura estadounidense (09:30 NY = 14:30 UTC) aparece en la barra `16:30` del servidor MT5 (+2 horas = `7200s`), y el pico de noticias NFP (08:30 NY = 13:30 UTC) aparece en la barra `15:30`. El cierre semanal del viernes ocurrió en la barra M1 de `23:54` servidor (`16:54` NY).

En consecuencia, `nanoliquidity/time_utils.py` calcula el desfase del servidor dinámicamente en cada instante mediante:

```python
offset_seconds = 7 * 3600 + ny_utcoffset_seconds  # +7200s en EST, +10800s en EDT
```

Esto alinea exactamente la medianoche `00:00` del servidor MT5 con el rollover bancario de `17:00 America/New_York`, evitando cualquier error durante cambios de horario de verano o durante la semana intermedia entre DST europeo y estadounidense.

## 3. Componentes del Sistema

| Módulo | Responsabilidad |
|---|---|
| `nanoliquidity/models.py` | Enumeraciones (`OperationalMode`, `ModalityId`, `SetupState`, `CloseReason`) y estructuras de dominio |
| `nanoliquidity/time_utils.py` | Conversión MT5 <-> UTC, zonas IANA, corte 00:00 ART, rollover 17:00 NY, feriados US y cierres anticipados |
| `nanoliquidity/config.py` | Esquema, validación estricta y persistencia atómica de `config.json` |
| `nanoliquidity/db.py` | SQLite WAL, migraciones versionadas (`schema_migrations`), transacciones atómicas y auditoría con deduplicación |
| `nanoliquidity/mt5_gateway.py` | Pasarela `MT5Gateway` / `RealMT5Gateway`, validación DEMO/USD/Hedge, retcodes y cálculo de margen/beneficio |
| `nanoliquidity/market_data.py` | Captura de velas cerradas (`close_time <= now_utc`), ticks frescos y detección de huecos |
| `nanoliquidity/liquidity.py` | Pivotes 2+2 sin repintado, estructura H1, sesiones, PDH/PDL por jornada verificada y consolidación a 1 tick |
| `nanoliquidity/strategy_liquidity.py` | Motor A compartido para V1 (`GOLD_LIQUIDITY_TREND`) y V2 (`GOLD_LIQUIDITY_FREE`) |
| `nanoliquidity/strategy_orb.py` | Motor B (`NASDAQ_OPENING_RANGE`) con rango `09:30-09:45` NY y retesteo obligatorio |
| `nanoliquidity/risk.py` | Selección del objetivo más cercano, lotaje redondeado hacia abajo, RR neto >= 4R, reserva atómica y prioridad alternada |
| `nanoliquidity/calendar_service.py` | Calendario económico real (Faireconomy JSON + adaptador MQL5 opcional) y verificación de cobertura |
| `nanoliquidity/execution.py` | Envío idempotente, `order_check`, reconciliación de fills/respuestas inciertas, cierres correctivos y cierre semanal |
| `nanoliquidity/accounting.py` | Contabilidad exclusiva NanoLiquidity, MFE/MAE, métricas matemáticas y comparativas |
| `nanoliquidity/clock.py` | Abstracción de reloj (`RealClock` / `VirtualClock`) inyectada en motor, riesgo, estrategias y DB |
| `nanoliquidity/history_downloader.py` | Descarga incremental MT5 (`H1`/`M15`/`M5`/`M1` + ticks Bid/Ask + calendario USD) en Parquet + `manifest.sqlite3` |
| `nanoliquidity/virtual_broker.py` | Broker Virtual compatible con `MT5Gateway` (ticks reales, gaps, slippage, latencia, swaps rollover y ambigüedad OHLC) |
| `nanoliquidity/parity.py` | Grabador de trazas Demo (`ParityRecorder`) y auditor determinista de paridad (`verify_trace_parity`) |
| `nanoliquidity/backtest.py` | Orquestador de backtesting con motor único (`NanoLiquidityEngine`), checkpoints pausa/reanudación, informes y replay gráfico independiente del CWD (`_resolve_run_files`) |
| `nanoliquidity/chart_export.py` | Generación de PNG M15/M1 en tema claro (`render_trade_png`) y ZIP de auditoría visual (`build_visual_audit_zip`) |
| `nanoliquidity/engine.py` | Loop principal autónomo (compartido entre `MONITOR_ONLY`, `DEMO_ORDERS` y `BACKTEST`) |
| `nanoliquidity/exports.py` | Generación de CSV, JSON y ZIP de diagnóstico libre de credenciales |
| `nanoliquidity/dashboard_api.py` | FastAPI + WebSocket `/ws/live` + endpoints `/api/backtest/*` + PBKDF2 + CSRF + SPA estática |
| `mql5/NanoLiquidityCalendarExporter.mq5` | Adaptador opcional MQL5 para exportar calendario nativo y sesiones reales `SymbolInfoSessionTrade` |

## 4. Arquitectura de Backtesting con Motor Único

- **Prohibición estructural de motores paralelos**: El modo `BACKTEST` instancia exactamente `NanoLiquidityEngine` con las mismas clases `LiquidityHunterEngine`, `NasdaqORBEngine`, `RiskBudgetManager`, `ExecutionManager`, `EconomicCalendarService` y `AccountingService`. Solo se intercambian adaptadores: `VirtualClock`, `VirtualBrokerGateway` y SQLite aislado por corrida (`data/backtests/<run_id>/run.sqlite3`).
- **Bloqueo de seguridad**: `NanoLiquidityEngine.__init__` lanza `RuntimeError` si `operational_mode == "BACKTEST"` se intenta sobre `RealMT5Gateway` o `RealClock`.
- **Calentamiento sin órdenes**: Durante `[warmup_start_utc, start_utc)` el motor ejecuta en `MONITOR_ONLY` construyendo sesiones, PDH/PDL, pivotes H1/M5 y rangos; al cruzar `start_utc` cambia a `BACKTEST` habilitando la ejecución virtual con `demo_orders_authorized=False` (solo activado vía virtual adapter).
- **Almacén Parquet**: `data/history/` separa particiones mensuales `bars/<SYM>/<TF>/<YYYY-MM>.parquet`, `ticks/<SYM>/<YYYY-MM>.parquet`, `calendar/<YYYY-MM>.parquet`, `specs/<SYM>.json` y el manifiesto `manifest.sqlite3`.

## 5. Puertos y Magic Numbers (Sin Conflictos)

- Puerto del Dashboard: **`127.0.0.1:8771`** (exclusivo; `NanoMachineGun` usa 8765/8768).
- Magic Numbers:
  - `GOLD_LIQUIDITY_TREND`: **`26120101`**
  - `GOLD_LIQUIDITY_FREE`: **`26120102`**
  - `NASDAQ_OPENING_RANGE`: **`26120103`**
  (Los proyectos previos `NanoMachineGun*` utilizan `26012031..26012034`).
