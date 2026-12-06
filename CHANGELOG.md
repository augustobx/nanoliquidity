# Registro de Cambios — NanoLiquidity

## [1.1.0] - 2026-12-06 — NanoLiquidity V1.1 (Precisión Causal, Broker Virtual y Mejora Estratégica)
### Corregido (Broker Virtual, Causalidad y Descargador)
- **Causalidad milisegundo estricta en `virtual_broker.py`**: registro de `signal_time_msc`, `request_time_msc`, `broker_arrival_time_msc`, `fill_time_msc`, `sl_tp_active_from_msc` y `close_time_msc`; cola cronológica de órdenes pendientes (`retcode=10008`, `PENDING_FILL`) cuando `latency_ms > 0`; filtro causal estricto `time_msc >= sl_tp_active_from_msc + 1` para evaluación SL/TP evitando falsos cierres en la misma marca de fill; y serialización completa de `pending_orders` y `closed_excursions` en `export_state`/`restore_state`.
- **Excursiones MFE/MAE e hitos 0.5R..4.0R verificados**: cálculo vectorizado con NumPy sobre ticks Bid/Ask reales (incluyendo operaciones sub-minuto y ticks de cierre) en `virtual_broker.py` y reconstrucción DEMO en `execution.py` + `accounting.py`, almacenando `milestone_times_json`, `excursion_coverage`, `time_to_tp_seconds`, `time_to_sl_seconds` y `closed_under_60s`.
- **Planificador cronológico unificado (`parity.py`)**: nuevo `ChronologicalEventPlanner` basado en min-heap que ordena sin colisiones `BAR_CLOSE`, `ORB_*`, `NY_ROLLOVER`, `NEWS_BLOCK_*` y eventos dinámicos `PENDING_ARRIVAL`.
- **Cálculo de swaps y escalado de puntos**: corrección en `risk.py` y `virtual_broker.py` para `swap_mode == 1` usando `(spec.point / spec.trade_tick_size)` y descuento configurable `execution.predictable_swap_days` (`1` por defecto en `config.json`).
- **Huecos de cierre anticipado / feriados (`history_downloader.py`)**: refinamiento de `_detect_df_bar_gaps` para no reportar falsos huecos durante cierres anticipados programados de EE. UU. (`>= 12:45 NY`, `diff >= 7200s`) ni feriados completos (`diff >= 14400s`), conservando la detección real de huecos intradía (`DATA_MISSING_GAP`).
- **Endpoint `/api/charts/data` para NAS100**: corregida llamada de respaldo en solo lectura a `NasdaqORBEngine.evaluate_opening_range` en `dashboard_api.py`.

### Cambiado (Reglas Estratégicas y Gestión de Riesgo V1.1)
- **TP Operativo Fijo en `4.0R` neto (`risk.py` & `execution.py`)**: `evaluate_trade_plan` exige espacio libre `>= 4.0R` hasta el objetivo `AVAILABLE` más cercano (`select_nearest_liquidity_target`), fija el TP exactamente en `4.0R` (`tp_method="FIXED_4R"`, sin extender artificialmente a 7R–18R), y permite ajuste post-fill del TP exclusivamente dentro del espacio de liquidez ya validado sin ampliar nunca el SL.
- **Motor A — XAUUSD (`strategy_liquidity.py`)**: confirmación mediante barrido causal M5 (`evaluate_causal_sweep`: `NORMAL_CROSS` / `GAP_THROUGH`, rechazando `TOUCH_ONLY` y `ALREADY_BEYOND`) -> recuperación M5 (`<= 3` velas) -> ruptura confirmada en M1 de pivote estructural `2+2` (origen `>= sweep_bar.open_time`, verificación no retroactiva sin rupturas previas) dentro de `15` minutos (`confirmation_window_minutes`), más inclusión explícita del spread Ask y auditoría completa de SL (`sl_audit`).
- **Motor B — NAS100 ORB (`strategy_orb.py`)**: retesteo completo multi-vela desde `breakout_bar.close_time` registrando `retest_extreme`, cálculo de SL estructural conservador comparando `retest_extreme` vs pivote M5 `2+2` confirmado dentro de la sesión post-OR-start sin lookahead, auditoría completa en `sl_audit` y actualización causal del ciclo de vida de niveles (`AVAILABLE`, `TOUCHED`, `SWEPT`, `CONSUMED`).

### Agregado (Observabilidad, Embudo y Entregables)
- **Catálogo estandarizado de 21 `RejectionCode`** en `models.py` y trazabilidad dual de embudo (setups únicos vs eventos de señal) + inspector de setup (`accounting.py`, `/api/funnel`, `/api/excursions`, `/api/setups/{id}`).
- **Aislamiento de esquema V1.0**: lectura estricta `Database(..., read_only=True)` y versión explícita `engine_version` (`1.0.0` vs `1.1.0`) conservando intactas las corridas históricas V1.0.
- **Dashboard y ZIP Visual V1.1**: badges `V1.0.0` / `V1.1.0`, tabla de excursiones `0.5R..4.0R`, embudo interactivo con filtros e inspector, marcadores `MFE`/`MAE` y auditoría de SL en Replay/PNG (`chart_export.py`), y exportable completo de auditoría de 10 artefactos + imágenes PNG sin credenciales.

---

## [1.0.0] - 2026-12-06 — NanoLiquidity V1.0
- Lanzamiento inicial autónomo completo con Motor Único (`engine.py`), estrategias V1/V2 (`GOLD_LIQUIDITY_TREND` / `GOLD_LIQUIDITY_FREE`) y V3 (`NASDAQ_OPENING_RANGE`), gestor de riesgo `>= 4R`, descargador incremental Parquet (`XAUUSD`/`NAS100`), `VirtualBrokerGateway`, paridad Demo vs Backtest, dashboard FastAPI en español bajo estándar NanoLabs Theme 2, y suite de 23 pruebas automatizadas.
