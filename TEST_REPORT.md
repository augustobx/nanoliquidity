# Reporte de Pruebas Automatizadas y UI — NanoLiquidity V1.2

**Entorno**: Windows / Python 3.13.6 / pytest 8.4.2 / SQLite WAL / Google Chrome Headless CDP  
**Restricción cumplida**: No se ejecutaron backtests completos ni pruebas de rentabilidad histórica sobre V1.2, ni se re-descargó el almacén histórico existente. Las corridas previas V1.0 (`bt_20261206_132049_c2b240`, `bt_high_fidelity_v1_0`), V1.1 (`bt_20261206_201928_8dcf50`) y `NanoMachineGun` permanecen intactas.

---

## 1. Suite Automatizada (`pytest` — 33/33 pruebas aprobadas)

| Archivo | Prueba | Escenarios V1.0 / V1.1 / V1.2 verificados | Estado |
|---|---|---|---|
| `tests/test_backtest_and_parity.py` | 5 pruebas | Prohibición MT5 real en backtest, realismo Broker Virtual, detección de huecos OHLC + ventanas conjuntas, aislamiento de warmup/pausa-reanudación y paridad determinista Demo vs Backtest | PASSED |
| `tests/test_dashboard_and_db.py` | 1 prueba | Métricas overnight, PF `None`, Auth PBKDF2 + CSRF, `/api/charts/data`, WebSocket `/ws/live`, ZIP sin credenciales y API `/api/backtest/*` | PASSED |
| `tests/test_engine_e2e.py` | 2 pruebas | E2E `MONITOR_ONLY` -> `DEMO_ORDERS` con flujo M1 V1.2, reinicio/reconciliación y 3 posiciones simultáneas V1+V2+V3 | PASSED |
| `tests/test_risk_and_execution.py` | 4 pruebas | Lotaje, presupuesto ART, correlación, calendario USD High y guardias Real/Netting/cierre semanal | PASSED |
| `tests/test_strategy_liquidity.py` | 4 pruebas | Gold BUY/SELL simétrico V1.2 (M1 barrido -> reclaim `<=3` -> confirmación M1 directa `<=3`), Ask spread SELL, `TOUCH_ONLY`/`ALREADY_BEYOND`/timeouts e `INSUFFICIENT_TARGET_SPACE` | PASSED |
| `tests/test_strategy_orb.py` | 2 pruebas | ORB BUY/SELL DST, rango incompleto, feriado, falso rompimiento, timeout y ventana extendida `11:05 NY` (`COMPLETE`) / `16:05 NY` (`WINDOW_CLOSED`) | PASSED |
| `tests/test_time_and_liquidity.py` | 4 pruebas | Alineación DST Pepperstone, corte 00:00 ART, pivotes 2+2 sin lookahead y sesiones/PDH/PDL | PASSED |
| `tests/test_v11_comprehensive.py` | 5 pruebas | Causalidad ms, swap + ajuste post-fill sin ampliar SL, rechazo de pivotes M1 rotos, exclusión `PRE_BREAKOUT_REJECTED` en ORB, compatibilidad V1.0 y ZIP visual | PASSED |
| `tests/test_v12_comprehensive.py` | `test_v12_session_day_completeness_and_m15_eqh_eql_lifecycle` | Umbrales `>=80%` día / `>=95%` sesión, swings M15 `2+2` con TTL 24h, zonas `EQH`/`EQL`, consolidación priorizada y `intermediate_structural_refs` sin bloquear `4R` | PASSED |
| `tests/test_v12_comprehensive.py` | `test_v12_gold_rejection_50pct_wick_dedup_reentry_and_zero_range` | Rechazos M1 (`>=50%` mecha), descarte de mecha `<50%` (`REJECTION_WICK_TOO_SMALL`), barras de rango cero, deduplicación SWEEP/REJECTION y control de re-entrada | PASSED |
| `tests/test_v12_comprehensive.py` | `test_v12_nasdaq_orb_1600_early_close_no_dup_rearm_and_post_breakout_sl` | ORB activo `14:00–14:15 NY`, cierre anticipado Black Friday `13:15 NY`, `rearm_ready` tras cierre dentro de OR y exclusión de pivote pre-breakout (`20600`) | PASSED |
| `tests/test_v12_comprehensive.py` | `test_v12_virtual_broker_same_ms_tick_causality_and_buy_sell_symmetry` | Evaluación causal secuencial de múltiples ticks reales en el mismo milisegundo tras fill (`fill_tick_seq` / `last_tick_idx`) | PASSED |
| `tests/test_v12_comprehensive.py` | `test_v12_integrity_audit_calendar_holidays_and_parity_optimizer` | Clasificación `UNVERIFIABLE_CLOSURE` en días hábiles sin respaldo, exclusión de heurística `>=12:45`, auditoría NumPy de ticks mismo-ms vs duplicados y `RuntimeEventAdapter` | PASSED |
| `tests/test_v12_comprehensive.py` | `test_v12_funnel_breakdowns_rejected_setup_chart_api_and_zip` | Aislamiento de warmup por defecto, embudos Oro/NASDAQ separados, endpoint `/setups/{id}/chart` para setups rechazados, PNG con zonas EQH/EQL y `extended_breakdowns` en ZIP | PASSED |

---

## 2. Verificación Real en Navegador Chromium Headless vía CDP (`127.0.0.1:8789`)

Ejecutada sobre instancia aislada de `uvicorn` con copia de solo lectura del almacén histórico y corridas históricas previas (`verify_browser_v12.py`):
- **Login y marca**: acceso autenticado mediante `#nl-login-form`, verificación de encabezado `NanoLiquidity V1.2` y `<title>NanoLiquidity V1.2 — Trading Algorítmico · NanoLabs</title>`.
- **Gráficos interactivos (`XAUUSD` y `NAS100`)**: renderizado real de `<canvas>` (`LightweightCharts v4.2.1`) en vivo, con los 8 toggles de capas (`PDH/PDL y Sesiones`, `Swings M15 (2+2)`, `Zonas EQH/EQL`, `Niveles consumidos/exp.`, `Rangos en formación`, `Opening Range NAS100`, `Pivotes 2+2`, `Barridos / Rechazos / ORB`).
- **Backtesting y Auditoría Visual**: validación de defaults del formulario (`warmup=14`, `capital=10000`, `risk=25`, `budget=100`, `min_rr=4`, `V1/V2/V3=true`, `ticks=true`, `news=true`, `latency=0`, `slippage=0`) sin lanzar nueva simulación; inspección de la corrida V1.1 preservada `bt_20261206_201928_8dcf50`, verificando desglose cuantitativo extendido V1.2, `EMBUDO ORO (V1 + V2)` (`112 conf. -> 55 ops`, `TP/SL: 7/48`), `EMBUDO NASDAQ ORB (V3)` (`110 rupt. -> 4 ops`, `OR Válidos: 69`, `TP/SL: 2/2`), reconstrucción gráfica simultánea de setup rechazado (`#bt-setup-chart`) y operación ejecutada (`#bt-trade-chart`), y descargas `200 OK` de `trade-image?tf=M15`, `tf=M1` y `visual-audit.zip`.
- **Consola JS y Red**: `0` errores de consola, `0` excepciones no capturadas y `0` peticiones HTTP fallidas (`>= 400`).
