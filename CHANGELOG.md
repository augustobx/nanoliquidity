# Registro de Cambios — NanoLiquidity

## [1.2.0] - 2026-12-07 — NanoLiquidity V1.2 (Unificación M1, Rechazos, Liquidez M15/EQH/EQL, ORB hasta 16:00 NY e Integridad Real)

### Corregido (Motor, Broker Virtual, ORB, UI e Integridad)
- **Bug de SL pre-breakout en NAS100 ORB (`strategy_orb.py`)**: `_compute_structural_sl` prohíbe usar pivotes anteriores al cierre de `breakout_bar` (`PRE_BREAKOUT_REJECTED`) o confirmados tras el gatillo (`FUTURE_UNCONFIRMED_REJECTED`), evitando distancias SL heredadas de `82.3–469.9 pts` observadas en V1.0/V1.1.
- **Causalidad en ticks del mismo milisegundo (`virtual_broker.py`)**: `fill_tick_seq` y `last_tick_idx` evalúan todos los ticks subsecuentes dentro del mismo milisegundo (`i0 = max(ms_left, last_idx + 1)`), eliminando el salto silencioso de eventos posteriores al fill ocurridos en la misma marca `time_msc`.
- **Monotonicidad al reanudar / planificar eventos (`parity.py`)**: `ChronologicalEventPlanner.push` filtra marcas anteriores a `self.start_utc` para impedir retrocesos del reloj virtual durante warmup/checkpoints.
- **Auditoría real sin heurísticas en `history_downloader.py`**: eliminada la suposición de feriados por duración y cierres anticipados `>= 12:45 NY`; añadida clasificación `UNVERIFIABLE_CLOSURE`, extracción de feriados desde calendario, auditoría NumPy vectorizada de ticks (`_audit_symbol_ticks`) separando `same_ms_distinct` de duplicados exactos, y ordenación `bar_first_gaps` para no truncar huecos OHLC por micro-huecos de ticks.
- **Compatibilidad del dashboard (`dashboard_api.py`, `backtest.py`, `charts.js`, `app.js`)**: corregida lambda `_with_mt5` en `/api/charts/data`, parámetro `cfg=` hacia `compute_sessions_and_liquidity`, recálculo compatible de `gold_funnel`/`nasdaq_funnel` en `load_backtest_report` para reportes V1.0/V1.1 heredados, instancias independientes `financialCharts[containerId]` para renderizar simultáneamente `#bt-trade-chart` y `#bt-setup-chart`, y vista de ancho completo para `Setups Recientes Auditables`.

### Cambiado (Reglas Estratégicas V1.2)
- **Motor A — XAUUSD (`strategy_liquidity.py`)**: simplificación y unificación directa en **`M1`** con dos familias mutuamente excluyentes por barra — `LIQUIDITY_SWEEP` (barrido -> reclaim M1 `<=3` velas -> confirmación cuerpo M1 `<=3` velas) y `LIQUIDITY_REJECTION` (toque de zona/tolerancia + cierre válido + mecha `>=50%` + confirmación M1 `<=3` velas, protección rango cero y control de salida previa de zona), Spread Ask en `SELL` y todas las sesiones habilitadas.
- **Mapa de Liquidez (`liquidity.py`) y Riesgo (`risk.py`)**: umbrales estrictos de completitud (`>=80%` día `PDH`/`PDL`, `>=95%` sesiones Asia/Londres/NY), swings M15 (`2+2`, TTL `24h`), zonas `M15_EQUAL_HIGHS`/`M15_EQUAL_LOWS` (`3..48` velas M15, tolerancia `max(2 ticks, 5% mediana 20 barras)`), consolidación prioritaria `DAILY > SESSION > M15_EQUAL_LEVELS > M15_STRUCTURE` y registro informativo de `intermediate_structural_refs` sin que swings M15 aislados bloqueen objetivos `4R`.
- **Motor B — NAS100 ORB (`strategy_orb.py` & `time_utils.py`)**: extensión de ventana operativa hasta **`16:00 NY`** (con ajuste automático a cierres anticipados/feriados vía `resolve_orb_effective_end_utc`) y control `rearm_ready` para evitar rompimientos duplicados tras cierres consecutivos fuera del rango y permitir rearmado limpio al reingresar al OR.

### Agregado (Observabilidad, Pruebas y Auditoría Visual V1.2)
- **29+ códigos `RejectionCode`** en `models.py` (`REJECTION_WICK_TOO_SMALL`, `CONFIRMATION_NOT_VALID`, `LEVEL_EXPIRED`, `SETUP_EXTREME_INVALIDATED`, `DUPLICATE_SETUP`, etc.) e inferencia retrocompatible en `accounting.py`.
- **Reconstrucción visual de setups rechazados**: endpoint `GET /api/backtest/runs/{run_id}/setups/{setup_id}/chart`, función `get_backtest_setup_chart`, botones `Ver gráfico` en `Setups Recientes Auditables` y visualización de zonas `EQH/EQL` + capas conmutables en `charts.js`, PNG y `visual-audit.zip`.
- **Estadísticas desagregadas (`compute_extended_breakdowns`)**: dirección, tipo de setup (`SWEEP` vs `REJECTION` vs `ORB`), nivel de liquidez, sesión, día de semana, mes y distancia de SL.
- **Suite V1.2 (`tests/test_v12_comprehensive.py` + suite completa)**: `33/33` pruebas aprobadas en `pytest` y verificación independiente en Chromium headless CDP con `0` errores de consola o red.

---

## [1.1.0] - 2026-12-06 — NanoLiquidity V1.1 (Precisión Causal, Broker Virtual y Mejora Estratégica)
- Causalidad milisegundo estricta en `VirtualBrokerGateway`, excursiones MFE/MAE e hitos `0.5R..4.0R`, planificador `ChronologicalEventPlanner`, TP operativo fijo `4.0R` neto (`FIXED_4R`) con remediación post-fill sin ampliar SL, barrido M5 -> reclaim M5 -> pivote M1 `2+2` en oro, retesteo multi-vela y SL estructural en NAS100 ORB, catálogo de 21 `RejectionCode`, embudo dual y paquete `visual-audit.zip`.

---

## [1.0.0] - 2026-12-06 — NanoLiquidity V1.0
- Lanzamiento inicial autónomo completo con Motor Único (`engine.py`), estrategias V1/V2 y V3, gestor de riesgo `>= 4R`, descargador incremental Parquet (`XAUUSD`/`NAS100`), `VirtualBrokerGateway`, paridad Demo vs Backtest, dashboard FastAPI bajo estándar NanoLabs Theme 2 y suite de 23 pruebas automatizadas.
