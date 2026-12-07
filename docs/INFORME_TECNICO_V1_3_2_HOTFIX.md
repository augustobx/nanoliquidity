# NanoLiquidity V1.3.2 — Hotfix de Reloj Virtual, Diagnóstico de Errores, Recuperación y Rendimiento

**Fecha:** 2026-12-07  
**Versión del motor (`ENGINE_VERSION`):** `1.3.2`  
**Repositorio:** `C:\NanoLabs\NanoLiquidity`  
**Modo operativo (`config.json`):** `MONITOR_ONLY` (`NanoMachineGun` sin modificar)

---

## 1. Causa Raíz y Corrección Cronológica del Reloj Virtual

### 1.1 Diagnóstico de la corrida fallida `bt_20261207_203341_d63690`
- **Error registrado:** `El reloj virtual no puede retroceder (1792498499.999 < 1792498500.0)` al procesar el borde horario/noticias `1792498500.0` con órdenes LIMIT pendientes activas (`order_ticket = 10035` en `XAUUSD`).
- **Defecto original en `BacktestRunner.run` (`nanoliquidity/backtest.py`):** se fijaba primero `clock.set_time(float(t))` en `1792498500.0` y luego se invocaba `vbroker.advance_to(float(t) - 0.001)` (`1792498499.999`), lo que intentaba actualizar `VirtualClock` hacia atrás y además llamaba un ciclo completo `engine.run_once(t_sec)` con `t = 1792498500` mientras el broker permanecía en `t - 0.001`.

### 1.2 Solución causal estricta sin tolerancias artificiales
1. En `nanoliquidity/backtest.py` (`BacktestRunner.run`), cuando el instante `cur_t` coincide con un borde de cancelación (`NEWS_BLOCK_START`, `WEEKLY_CLOSE`, `ORB_CUTOFF`, `SMC_WINDOW_END`) y existen órdenes LIMIT activas:
   - Primero, si `(cur_t - 0.001) > vbroker._last_advance_utc + 1e-9`, el broker avanza **solo hasta `cur_t - 0.001`** (`vbroker.advance_to(cur_t - 0.001)`), manteniendo `VirtualClock` estrictamente monótono hacia adelante y resolviendo cualquier tick/fill/expiración previo al borde sin ejecutar aún estrategia con timestamp futuro.
   - Luego se avanza `clock.set_time(cur_t)` y se ejecuta **exclusivamente** `engine.process_boundary_limit_cancellations(t_sec)` (`nanoliquidity/engine.py`, usando `feed=None` sin anticipar ticks de `cur_t`) para emitir las cancelaciones efectivas en `cur_t` (respetando latencia: con `latency_ms=0` cancela antes de procesar ticks en `cur_t`; con `latency_ms > 0` encola `pending_cancel` en `cur_t + latency_ms`).
   - Finalmente se sincronizan `vbroker.advance_to(cur_t)` y el ciclo estratégico completo `engine.run_once(t_sec)` ambos en el instante exacto `cur_t`.
2. Se preservó intacta la protección anti-retroceso de `VirtualClock`.
3. En `nanoliquidity/parity.py` (`ChronologicalEventPlanner`), se agregó `"SMC_WINDOW_END": 32` y la programación explícita de bordes `SMC_WINDOW_END` y `WEEKLY_CLOSE` en `schedule_session_and_rollover_boundaries`, además de `peek_pending_events`, `export_state` y `restore_state`.

---

## 2. Diagnóstico Avanzado de Errores e Historial

- **Persistencia inmediata ante excepción (`nanoliquidity/backtest.py`):** el bloque `except Exception` registra de forma inmediata en `BacktestStore` (`runs_index.sqlite3`) `processed_events`, `current_utc`, `closed_trades`, `elapsed_seconds`, `error_message`, `error_traceback`, `error_diagnostics_json` y `perf_stats_json`, además de escribir `<run_dir>/error_diagnostic.json` con:
  - Timestamp exacto del fallo en UTC y ART (`failed_at_utc`, `failed_at_arg`).
  - Último evento procesado (`ts_utc`, `ts_arg`, `kinds`) y resumen/próximos eventos pendientes en el planificador.
  - Estado de `VirtualClock` y `VirtualBrokerGateway` (`virtual_clock_utc`, `vbroker_last_advance_utc/msc`, `balance`, `_tick_step_cap`).
  - Órdenes y posiciones existentes tanto en broker virtual como en `run.sqlite3`.
- **Migración no destructiva y compatibilidad histórica:** `BacktestStore._init_schema` agrega columnas mediante `ALTER TABLE` conservando intactas todas las corridas históricas (`bt_20261207_203341_d63690` y anteriores). `get_run_error_diagnostic` reconstruye diagnóstico retrospectivo en modo solo lectura para corridas previas fallidas sin `error_diagnostics_json`.
- **API y Dashboard (`nanoliquidity/dashboard_api.py`, `static/js/app.js`):**
  - Endpoints `GET /api/backtest/runs/{run_id}/error` y `GET /api/backtest/runs/{run_id}/error/download`.
  - La tabla de corridas muestra `error_message` directamente en fila y botón **Ver error**, el cual abre un modal forense con traceback completo, estado del reloj/broker, órdenes/posiciones, veredicto de recuperación y descarga JSON.

---

## 3. Auditoría Forense de `bt_20261207_203341_d63690` y Política de Recuperación Segura

- **Hallazgos en `data/backtests/bt_20261207_203341_d63690` (solo lectura, corrida conservada intacta):**
  - `runs_index.sqlite3`: `status='FAILED'`, `processed_events=64600/252971` (`25.54%`), `current_utc=1792497480`, `checkpoint_utc=1792461540`, `closed_trades=7`, `events_per_second=49.8`, `error_message='El reloj virtual no puede retroceder (1792498499.999 < 1792498500.0)'`.
  - `checkpoint.pkl`: snapshot guardado en `next_idx=64000`, `last_t_utc=1792461540.0` (`2026-10-20 01:59:00 UTC`), `0` posiciones abiertas, `0` órdenes limit activas, `12` deals en `vbroker_state`.
  - `run.sqlite3`: contiene operaciones y escrituras **posteriores** al checkpoint (`1792461540`): `position_id=10031` (`open=1792491940`, `close=1792497332`), `order_ticket=10030`, `order_ticket=10031` y orden activa `order_ticket=10035` (`PLACED`, `2026-10-20T12:10:00Z`), además de carecer de copia atómica SQLite sincronizada y del estado dinámico del planificador.
- **Decisión de recuperación:** **no reanudable con equivalencia garantizada; requiere reinicio.** `audit_run_recovery` y `/api/backtest/runs/{run_id}/resume` rechazan explícitamente su reanudación y conservan la corrida original intacta.
- **Checkpoints V1.3.2 (`checkpoint_format=2`):** para pausas limpias futuras, `_save_checkpoint` guarda respaldo atómico consistente `run.sqlite3.ckpt` (`Database.backup_to` mediante `sqlite3.Connection.backup`), estado completo del planificador (`planner_state`), versión de motor y hash de configuración; `resume=True` restaura `run.sqlite3.ckpt` solo tras superar `audit_run_recovery`.

---

## 4. Instrumentación y Optimización de Rendimiento Sin Sacrificar Causalidad

- **Cuellos de botella detectados tras `49.8 ev/s`:**
  1. `_persist_smc_data` (`nanoliquidity/engine.py`) reinsertaba cada 12 ciclos todas las zonas (`548` filas en `smc_zones_by_sym`), `active_setups` (`435`) y eventos ya existentes en SQLite. Se agregó deduplicación por firma de estado (`_persisted_zone_sig`, `_persisted_setup_sig`, `_persisted_smc_events`), omitiendo transacciones cuando no hay cambios netos y preservando filas SQLite bit a bit idénticas.
  2. `get_active_limit_watches()` consultaba `orders` en cada evento del bucle; se indexó por secuencia de transacciones confirmadas `Database.tx_seq` (`nanoliquidity/db.py`) manteniendo coherencia determinista en memoria.
- **Telemetría incorporada (`report["performance_breakdown"]` y `perf_stats_json`):** tiempos acumulados exactos en milisegundos para `smc_engine_ms`, `sqlite_queries_ms` (+ conteos `sqlite_query_count`, `sqlite_tx_count`), `htf_structures_ms`, `zone_updates_ms`, `persist_smc_ms`, `tick_processing_ms`, `pending_orders_ms`, `limit_step_ms` y `price_watch_ms`.
