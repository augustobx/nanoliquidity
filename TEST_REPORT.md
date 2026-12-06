# Reporte de Pruebas Automatizadas — NanoLiquidity V1.1

**Fecha de verificación**: 2026-12-06  
**Entorno**: Windows / Python 3.13.6 / pytest 8.4.2 / SQLite WAL  
**Restricción cumplida**: No se ejecutaron backtests completos ni pruebas históricas de rentabilidad sobre V1.1, ni se re-descargó el almacén histórico existente. Las corridas previas V1.0 (`bt_20261206_132049_c2b240` y `bt_high_fidelity_v1_0`) y `NanoMachineGun` permanecen intactos.

---

## 1. Suite Automatizada (`pytest` — 27 pruebas totales)

| Archivo | Prueba | Escenarios V1.0/V1.1 verificados | Estado |
|---|---|---|---|
| `tests/test_backtest_and_parity.py` | `test_safety_forbids_backtest_with_real_mt5_or_real_clock` | Prohibición de `BACKTEST` con `RealMT5Gateway` o `RealClock` | PASSED |
| `tests/test_backtest_and_parity.py` | `test_virtual_broker_realism_spread_gap_latency_rollover_and_ohlc_ambiguity` | Latencia, slippage extra, fill real ante gap, rollover 17:00 NY y ambigüedad OHLC `UNVERIFIABLE` | PASSED |
| `tests/test_backtest_and_parity.py` | `test_history_downloader_incremental_gaps_and_joint_period` | Descarga incremental Parquet, exclusión de cierres anticipados/feriados vs huecos reales `M5` y ventanas conjuntas | PASSED |
| `tests/test_backtest_and_parity.py` | `test_backtest_runner_warmup_isolation_zero_days_and_pause_resume` | Calentamiento, aislamiento SQLite viva, clasificación diaria V1.1 (`COMPLETO`, `SIN_OPERACIONES`, `EXCLUIDO_FALTA_DATOS`), pausa/reanudación con checkpoints | PASSED |
| `tests/test_backtest_and_parity.py` | `test_mandatory_strategic_parity_demo_trace_vs_virtual_replay` | Paridad determinista Demo vs Backtest (`verify_trace_parity`) y `code_manifest` con `engine_version=1.1.0` | PASSED |
| `tests/test_dashboard_and_db.py` | `test_history_yesterday_custom_overnight_metrics_and_exports` | Métricas overnight, PF `None`, Auth PBKDF2 + CSRF, `/api/charts/data`, WebSocket `/ws/live`, ZIP sin credenciales y API `/api/backtest/*` | PASSED |
| `tests/test_engine_e2e.py` | `test_engine_e2e_monitor_only_then_demo_orders_and_restart_reconciliation` | E2E `MONITOR_ONLY` -> `DEMO_ORDERS` con confirmación M1 V1.1, reinicio y reconciliación | PASSED |
| `tests/test_engine_e2e.py` | `test_engine_e2e_three_positions_live_demo_orders` | Ejecución simultánea V1 + V2 + V3 hasta límite 3 posiciones / USD 75 bajo reglas V1.1 | PASSED |
| `tests/test_risk_and_execution.py` | `test_lot_rounding_min_lot_margin_and_slippage_repair` | Redondeo hacia abajo, rechazo volumen mínimo, margen y reparación post-fill sin ampliar SL | PASSED |
| `tests/test_risk_and_execution.py` | `test_daily_budget_overnight_correlation_and_alternating_priority` | Presupuesto ART, reserva atómica, correlación y prioridad alternada V1/V2 | PASSED |
| `tests/test_risk_and_execution.py` | `test_news_blocking_and_calendar_health` | Bloqueo calendario vacío y ventana -15/+15 min USD High | PASSED |
| `tests/test_risk_and_execution.py` | `test_account_guards_uncertain_partial_fill_and_weekly_close` | Guardias Real/Netting, fill parcial, cierre anticipado Black Friday y respeto de magic ajeno | PASSED |
| `tests/test_strategy_liquidity.py` | `test_buy_valid_v11_m5_reclaim_m1_pivot_and_fixed_4r_tp` | V1.1 Gold BUY: barrido causal M5 -> reclaim -> pivote M1 2+2 -> TP fijo `4.0R` neto (`FIXED_4R`) | PASSED |
| `tests/test_strategy_liquidity.py` | `test_sell_valid_symmetric_with_ask_spread_sl` | V1.1 Gold SELL simétrico con suma explícita de spread Ask al SL auditado | PASSED |
| `tests/test_strategy_liquidity.py` | `test_causal_cross_touch_already_beyond_and_timeouts` | Clasificación `TOUCH_ONLY`, `ALREADY_BEYOND`, expiración `RECLAIM_TIMEOUT` y `STRUCTURE_NOT_AVAILABLE` | PASSED |
| `tests/test_strategy_liquidity.py` | `test_intermediate_liquidity_rejects_insufficient_space` | Bloqueo de objetivo intermedio con espacio `< 4.0R` (`INSUFFICIENT_TARGET_SPACE`) | PASSED |
| `tests/test_strategy_orb.py` | `test_orb_valid_breakout_buy_and_sell_plus_dst` | ORB BUY y SELL con retesteo obligatorio en EST y EDT | PASSED |
| `tests/test_strategy_orb.py` | `test_orb_incomplete_holiday_false_breakout_timeouts_and_after_11` | Rango incompleto, feriado, falso rompimiento, timeout y cierre horario > 11:00 NY | PASSED |
| `tests/test_time_and_liquidity.py` | `test_mt5_server_dst_alignment` | Conversión MT5↔UTC EST/EDT/Octubre | PASSED |
| `tests/test_time_and_liquidity.py` | `test_arg_day_bounds_and_broker_rollover` | Corte 00:00 ART y rollover 17:00 NY | PASSED |
| `tests/test_time_and_liquidity.py` | `test_pivots_no_lookahead_and_h1_classification` | Pivotes 2+2 confirmados sin lookahead | PASSED |
| `tests/test_time_and_liquidity.py` | `test_sessions_pdh_pdl_and_one_tick_consolidation` | Sesiones, PDH/PDL y consolidación 1 tick | PASSED |
| `tests/test_v11_comprehensive.py` | `test_virtual_broker_causality_ms_latency_pending_checkpoint_and_subminute_excursions` | Causalidad milisegundo (`10008` pendiente, `sl_tp_active_from_msc + 1ms`), hitos `0.5R..4.0R` sub-minuto y checkpoint/resume completo | PASSED |
| `tests/test_v11_comprehensive.py` | `test_fixed_4r_tp_swaps_and_post_fill_tp_adjustment_within_liquidity` | TP fijo 4R neto con swap (`swap_mode == 1`), ajuste TP post-fill dentro de liquidez validada sin tocar SL y cierre correctivo por breach de USD 25 | PASSED |
| `tests/test_v11_comprehensive.py` | `test_gold_v11_rejects_retroactive_m1_pivot_already_broken_before_reclaim` | Rechazo estricto de pivotes M1 ya rotos antes del reclaim M5 | PASSED |
| `tests/test_v11_comprehensive.py` | `test_nasdaq_orb_v11_full_retest_structural_sl_audit_and_level_lifecycle` | Retesteo completo multi-vela ORB, SL estructural conservador con pivote M5 auditado y ciclo `AVAILABLE -> CONSUMED` | PASSED |
| `tests/test_v11_comprehensive.py` | `test_funnel_excursion_audit_versioning_and_visual_audit_zip` | Versionado V1.0 vs V1.1, embudo dual filtrado, auditoría `0.5R..4.0R`, PNG y `visual-audit.zip` completo sin credenciales | PASSED |

---

## 2. Verificación Acotada de Servidor Dashboard y JS/DOM (`127.0.0.1:8781`, solo lectura)

Ejecutada sobre instancia aislada de `uvicorn` con copia de solo lectura del historial y corridas V1.0:
- **Sintaxis JS y coherencia DOM**: `node --check` sobre `static/js/app.js` y `static/js/charts.js` sin errores; verificación cruzada de IDs DOM (`91` IDs definidos, `0` referencias estáticas faltantes).
- **Endpoints autenticados en vivo (`200 OK`)**: `/api/overview` (`engine_version=1.1.0`, `MONITOR_ONLY`), `/api/funnel`, `/api/excursions`, `/api/charts/data` para `XAUUSD M5` (`300` velas, `8` niveles) y `NAS100 M15` (`300` velas, `9` niveles; validación adicional tras corregir llamada `evaluate_opening_range`), `/api/backtest/runs` (badges `V1.0.0` sobre `bt_20261206_132049_c2b240` y `bt_high_fidelity_v1_0`), `/api/backtest/runs/{id}/funnel`, `/excursions`, `/setups/{id}`, `/chart/{pid}`, `/trade-image/{pid}` PNG válido y `/export/visual-audit.zip` (`44` archivos: 34 PNG + 10 CSV/JSON de auditoría).
- *Nota sobre CDP*: La inspección visual automática en Chrome remoto vía `chrome_devtools` no pudo conectarse en esta sesión por ausencia de puerto DevTools activo en el equipo anfitrión; todas las comprobaciones funcionales de interfaz, endpoints, renderizado PNG/ZIP, JS y DOM se validaron directamente vía servidor real y pruebas automatizadas.
