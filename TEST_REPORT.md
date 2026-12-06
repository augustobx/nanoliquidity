# Reporte de Pruebas Automatizadas — NanoLiquidity V1.0

**Fecha de ejecución**: 2026-12-06  
**Entorno**: Windows / Python 3.13.6 / pytest 8.4.2 / SQLite WAL  
**Resultado global**: **23/23 pruebas aprobadas (`23 passed in 61.66s`)** con `FakeMT5Gateway`, `VirtualBrokerGateway`, `HistoryWarehouse` y FastAPI `TestClient`, más **verificación visual real en Chrome `158.0.8127.108` vía CDP (`0` errores de consola/HTTP, PNG M15/M1 y ZIP visual de 34 imágenes validados)**.

## 1. Cobertura por Archivo y Escenario

| Archivo | Prueba | Escenarios verificados | Estado |
|---|---|---|---|
| `tests/test_time_and_liquidity.py` | `test_mt5_server_dst_alignment` | Conversión MT5<->UTC en invierno EST (+7200s), verano EDT (+10800s) y semana intermedia Oct 28 | PASSED |
| `tests/test_time_and_liquidity.py` | `test_arg_day_bounds_and_broker_rollover` | Corte 00:00 ART y rollover operativo del broker a las 17:00 NY | PASSED |
| `tests/test_time_and_liquidity.py` | `test_pivots_no_lookahead_and_h1_classification` | Pivotes 2+2 confirmados solo tras cierre de vela `i+2` (sin lookahead) y sesgo H1 | PASSED |
| `tests/test_time_and_liquidity.py` | `test_sessions_pdh_pdl_and_one_tick_consolidation` | Sesiones formando/completas, PDH/PDL de jornada previa y consolidación a 1 tick con etiquetas preservadas | PASSED |
| `tests/test_strategy_liquidity.py` | `test_buy_valid_and_v1_v2_comparison` | BUY válido completo, RR >= 4R, filtro H1 Alcista/Bajista/Lateral/Indeterminada (V1 vs V2) | PASSED |
| `tests/test_strategy_liquidity.py` | `test_sell_valid_symmetric` | SELL simétrico completo con barrido, recuperación misma vela, MSS y gatillo M1 | PASSED |
| `tests/test_strategy_liquidity.py` | `test_sweep_without_reclaim_and_touch_not_sweep` | Toque exacto rechazado como barrido; expiración tras 3 velas M5 sin recuperación | PASSED |
| `tests/test_strategy_liquidity.py` | `test_mss_wick_only_mss_timeout_and_retest_timeout_and_extreme_break` | Mecha sin cierre rechazada en MSS, expiración 6 velas M5, ruptura de extremo de barrido, expiración 15m | PASSED |
| `tests/test_strategy_liquidity.py` | `test_intermediate_liquidity_rejects_insufficient_rr` | Nivel de liquidez intermedio no ignorado -> rechazo por RR < 4R | PASSED |
| `tests/test_strategy_orb.py` | `test_orb_valid_breakout_buy_and_sell_plus_dst` | ORB BUY y SELL con retesteo obligatorio en EST y EDT | PASSED |
| `tests/test_strategy_orb.py` | `test_orb_incomplete_holiday_false_breakout_timeouts_and_after_11` | Rango incompleto, feriado Thanksgiving, falso rompimiento, timeout 15m y bloqueo > 11:00 NY | PASSED |
| `tests/test_risk_and_execution.py` | `test_lot_rounding_min_lot_margin_and_slippage_repair` | Redondeo hacia abajo (`0.04`), volumen mínimo incompatible, margen insuficiente, cierre correctivo por slippage post-fill y fallo SL/TP | PASSED |
| `tests/test_risk_and_execution.py` | `test_daily_budget_overnight_correlation_and_alternating_priority` | Ganancias no restauran pérdidas, reserva overnight, reserva atómica, exposición correlacionada y prioridad alternada V1/V2 | PASSED |
| `tests/test_risk_and_execution.py` | `test_news_blocking_and_calendar_health` | Bloqueo por calendario vacío y ventana -15/+15 min de noticia USD High impact | PASSED |
| `tests/test_risk_and_execution.py` | `test_account_guards_uncertain_partial_fill_and_weekly_close` | Rechazo Real y Netting, respuesta incierta (`None`), duplicado, fill parcial, cierre anticipado Black Friday (`13:15` vs `14:45`), cierre fallido con alerta crítica y respeto a magic ajeno | PASSED |
| `tests/test_dashboard_and_db.py` | `test_history_yesterday_custom_overnight_metrics_and_exports` | Historial ayer/custom, cruce de medianoche, PF `None` sin pérdidas, Auth + CSRF, WebSocket `/ws/live`, config atómica, gráficos, ZIP sin credenciales y API completa `/api/backtest/*` | PASSED |
| `tests/test_backtest_and_parity.py` | `test_safety_forbids_backtest_with_real_mt5_or_real_clock` | Prohibición de `operational_mode=BACKTEST` con `RealMT5Gateway` o `RealClock` | PASSED |
| `tests/test_backtest_and_parity.py` | `test_virtual_broker_realism_spread_gap_latency_rollover_and_ohlc_ambiguity` | Latencia, slippage extra, fills reales ante gap más allá del SL, rollover swap 17:00 NY 3x y ambigüedad SL/TP OHLC marcada `UNVERIFIABLE` | PASSED |
| `tests/test_backtest_and_parity.py` | `test_history_downloader_incremental_gaps_and_joint_period` | Descubrimiento incremental Parquet, detección de huecos M5 y ventanas conjuntas M1 vs alta fidelidad | PASSED |
| `tests/test_backtest_and_parity.py` | `test_backtest_runner_warmup_isolation_zero_days_and_pause_resume` | Calentamiento sin trades, aislamiento de DB viva, clasificación días 0-ops vs excluidos, gráficos sin fuga, CSV/JSON y pausa/reanudación con checkpoints | PASSED |
| `tests/test_backtest_and_parity.py` | `test_mandatory_strategic_parity_demo_trace_vs_virtual_replay` | Auditoría determinista Demo vs Backtest (`verify_trace_parity`): 0 diferencias en señales, transiciones, rechazos y solicitudes + SHA-256 de módulos | PASSED |
| `tests/test_engine_e2e.py` | `test_engine_e2e_monitor_only_then_demo_orders_and_restart_reconciliation` | Ciclo E2E `MONITOR_ONLY`, señal común V1/V2 rechazada solo por H1, feed obsoleto, recuperación post-reinicio y reconciliación TP | PASSED |
| `tests/test_engine_e2e.py` | `test_engine_e2e_three_positions_live_demo_orders` | Ejecución simultánea `DEMO_ORDERS` de V1, V2 y V3 hasta el tope de 3 posiciones | PASSED |

## 2. Verificación Real de Solo Lectura con MetaTrader 5

Ejecutado sobre `Pepperstone-Demo:61646307` (`trade_mode=0`, `margin_mode=2`, `USD`, `balance=10811.78`) en modo `MONITOR_ONLY` el `2026-12-06`:
- **Conexión y seguridad**: Validada sin envío de órdenes (`0` órdenes enviadas, `0` posiciones abiertas).
- **Feed en fin de semana**: Detectó correctamente `Cotización obsoleta (109912.8s > 5.0s; mercado cerrado o feed detenido)` y bloqueó operabilidad.
- **Niveles reales calculados**: 20 niveles persistidos (`PDH/PDL`, `ASIA`, `LONDRES`, `NUEVA_YORK` para `XAUUSD` y `NAS100`, además de `PREV_RTH` y `OVERNIGHT` para `NAS100`).
- **Calendario económico real**: Sincronizado desde `FAIRECONOMY_FF_JSON` (`106` eventos, `status=OK`).

## 3. Ejecución Histórica Real y Primer Backtest Verificable

- **Descarga completa Pepperstone-Demo (`download_all`)**:
  - `XAUUSD`: `H1` (`64,285`), `M15` (`232,288`), `M5` (`679,798`) desde `2014-01-01`; `M1` (`1,001,374`) desde `2024-02-07`; `TICKS` (`38,298,478` Bid/Ask reales) desde `2026-08-28`.
  - `NAS100`: `H1` (`64,165`), `M15` (`231,094`), `M5` (`675,779`) desde `2014-01-01`; `M1` (`1,000,000`) desde `2024-02-07`; `TICKS` (`20,854,464` Bid/Ask reales) desde `2026-08-28`.
  - `USD_CALENDAR`: `75,594` eventos reales (`2014-01` → `2026-12`).
- **Corrida verificada `bt_high_fidelity_v1_0` (`98.36` días activos + `14` días warmup)**:
  - `110,284` eventos M1 en `737.4s` (`149.6 ev/s`); `17/17` operaciones certificadas `VERIFIED` por ticks Bid/Ask reales; `0` discontinuidades; `85` días válidos (`73` sin ops), `0` días excluidos; resultado `-406.66 USD` (`-4.07%`, DD máx. `USD 447.56 / 4.46%`).
