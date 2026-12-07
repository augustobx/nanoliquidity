# Informe de Auditoría Técnica Interna — NanoLiquidity V1.2

**Modo operativo en `config.json`**: `"MONITOR_ONLY"` (`version: "1.2.0"`, órdenes `DEMO_ORDERS` y `LIVE` deshabilitadas).  
**Restauración Git V1.1 preservada**: rama `restore/v1.1` y etiqueta `v1.1-restore` en commit `2fe3e9e7ca41c35a22eecbeab288b2cc3aa589c8`.

---

## 1. Matriz de Requisitos V1.2 vs Estado Verificado

| Área / Mejora V1.2 | Implementación Verificada | Estado |
|---|---|---|
| Punto de restauración Git + preservación de bases previas | `restore/v1.1` + tag `v1.1-restore`; `bt_20261206_132049_c2b240`, `bt_high_fidelity_v1_0` y `bt_20261206_201928_8dcf50` intactos bajo `read_only=True` | `VERIFIED` |
| Integridad de sesiones (`>=95%`), día previo (`>=80%`), swings M15 (`24h` TTL) y `EQH`/`EQL` | `liquidity.py` (`compute_sessions_and_liquidity`, `compute_m15_structural_and_equal_levels`, consolidación jerárquica por prioridad) + `risk.py` (`collect_intermediate_m15_references`) | `IMPLEMENTED_AND_TESTED` |
| Motor A XAUUSD V1.2 unificado en M1 (`LIQUIDITY_SWEEP` + `LIQUIDITY_REJECTION`) | `strategy_liquidity.py` (confirmación M1 directa `<=3` velas, mecha `>=50%`, protección rango cero, re-rechazo tras salida de zona, spread Ask SELL, todas las sesiones) | `IMPLEMENTED_AND_TESTED` |
| Motor B NAS100 ORB V1.2 hasta `16:00 NY`, `rearm_ready` y SL post-breakout | `strategy_orb.py` + `time_utils.py` (`resolve_orb_effective_end_utc`, exclusión explícita `PRE_BREAKOUT_REJECTED` / `FUTURE_UNCONFIRMED_REJECTED`, control de duplicados consecutivos) | `IMPLEMENTED_AND_TESTED` |
| Causalidad mismo-ms en `VirtualBrokerGateway` & optimización de paridad | `virtual_broker.py` (`fill_tick_seq` + `last_tick_idx`) + `parity.py` (`schedule_bar_closes`, `RuntimeEventAdapter`) | `IMPLEMENTED_AND_TESTED` |
| Auditoría real de ticks/velas/calendario sin heurísticas | `history_downloader.py` (`_extract_calendar_holidays_from_df`, `UNVERIFIABLE_CLOSURE`, `_audit_symbol_ticks` vectorizado, `bar_first_gaps`) y manifiesto reconstruido en solo lectura | `IMPLEMENTED_AND_TESTED` |
| Estadísticas desagregadas, embudos Oro/NASDAQ, warmup y gráfico de setups rechazados | `accounting.py` (`compute_extended_breakdowns`, `compute_funnel_report` con `gold_funnel`/`nasdaq_funnel` y filtro `include_warmup`), `backtest.py` (`get_backtest_setup_chart`), `dashboard_api.py`, `chart_export.py` | `IMPLEMENTED_AND_TESTED` |
| Dashboard V1.2 + verificación real Chromium headless CDP | `static/index.html`, `static/js/app.js`, `static/js/charts.js` (`financialCharts[containerId]`, 8 toggles, tablas responsivas); `0` errores consola/red en Chromium CDP | `IMPLEMENTED_AND_TESTED` |

---

## 2. Resultado Real de Auditoría del Manifiesto Histórico (`manifest.sqlite3`, solo lectura)

La reconstrucción sin re-descarga (`wh.rebuild_coverage_and_integrity()`) sobre `C:\NanoLabs\NanoLiquidity\data\history` verificó:
- **Ventana conjunta de alta fidelidad**: `2026-08-28T13:21:26+00:00` → `2026-12-04T21:54:59+00:00` (`98.36` días).
- **`XAUUSD TICKS`**: `38,298,478` ticks (`dups=0`, `mismo_ms=21`, `inválidos=0`, `no_mono=0`, `cobertura M1=99.99%`, `3` huecos confirmados → estado `CON_HUECOS`).
- **`NAS100 TICKS`**: `20,854,464` ticks (`3` huecos confirmados → estado `CON_HUECOS`).
- **`XAUUSD M1` / `NAS100 M1`**: `27` huecos / `53` huecos respectivamente (`CON_HUECOS`).
- **`USD_CALENDAR`**: `75,594` eventos (`OK`).

---

## 3. Bases Históricas Preservadas y Política de Ejecución

- **Corrida V1.0 (`bt_20261206_132049_c2b240` / `bt_high_fidelity_v1_0`)**: preservada intacta (`17` operaciones, `-406.66 USD`, capital final `9,593.34 USD`).
- **Corrida V1.1 (`bt_20261206_201928_8dcf50`)**: preservada intacta (`59` operaciones, `9` ganadoras / `50` perdedoras, win rate `15.25%`, `-242.47 USD`, capital final `9,757.53 USD`), compatible con el embudo dual y reconstrucción gráfica V1.2 en solo lectura.
- **Política cumplida**: Durante el desarrollo de V1.2 **no** se ejecutaron nuevos backtests completos ni optimizaciones retrospectivas; dicha ejecución queda exclusivamente a criterio del propietario desde el dashboard.
