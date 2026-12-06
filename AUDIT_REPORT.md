# Informe de Auditoría Técnica Interna — NanoLiquidity V1.1

**Modo operativo en `config.json`**: `"MONITOR_ONLY"` (`version: "1.1.0"`, órdenes `DEMO_ORDERS` y `LIVE` deshabilitadas).

---

## 1. Matriz de Requisitos V1.1 vs Estado Verificado

| Área / Corrección V1.1 | Implementación Verificada | Estado |
|---|---|---|
| Causalidad milisegundo y orden de llegada en `VirtualBrokerGateway` | `virtual_broker.py` (`pending_orders` con `retcode=10008`, `signal/request/arrival/fill/sl_tp_active_from/close_time_msc`, filtro `>= active + 1ms`, checkpoint/resume completo) | `IMPLEMENTED_AND_TESTED` |
| Motor Único & Planificador Cronológico min-heap | `parity.py` (`ChronologicalEventPlanner`) + `backtest.py` (`engine_version=1.1.0`, clasificación diaria V1.1 y `denominator_policy`) | `IMPLEMENTED_AND_TESTED` |
| Cálculo exacto de excursiones MFE/MAE e hitos `0.5R..4.0R` | `virtual_broker.py` (vectorizado NumPy incl. sub-minuto y ticks de cierre) + `execution.py` + `accounting.py` (`compute_excursion_audit`) | `IMPLEMENTED_AND_TESTED` |
| TP Operativo Fijo `4.0R` neto + swaps + remediación post-fill sin ampliar SL | `risk.py` (`_solve_fixed_rr_tp_price`, `swap_mode==1`, `predictable_swap_days=1`) + `execution.py` (`_recompute_tp_for_4r_within_target`) | `IMPLEMENTED_AND_TESTED` |
| Motor A XAUUSD V1.1 (barrido causal -> reclaim M5 -> ruptura pivote M1 2+2) | `liquidity.py` (`evaluate_causal_sweep`) + `strategy_liquidity.py` (pivotes no retroactivos, spread Ask en SELL, ciclo `AVAILABLE/TOUCHED/SWEPT/CONSUMED`) | `IMPLEMENTED_AND_TESTED` |
| Motor B NAS100 ORB V1.1 (retesteo multi-vela + SL estructural con M5 2+2) | `strategy_orb.py` (`_compute_structural_sl`, `_update_nas100_level_lifecycle`, `sl_audit`) | `IMPLEMENTED_AND_TESTED` |
| Catálogo estandarizado de 21 `RejectionCode` y embudo dual filtrable | `models.py` + `accounting.py` (`compute_funnel_report`, `get_setup_detail`) | `IMPLEMENTED_AND_TESTED` |
| Descargador: exclusión de cierres anticipados / feriados US sin ocultar huecos | `history_downloader.py` (`_detect_df_bar_gaps` refinado) | `IMPLEMENTED_AND_TESTED` |
| Preservación estricta V1.0 y solo lectura histórica | `db.py` (`read_only=True`), corridas `bt_20261206_132049_c2b240` y `bt_high_fidelity_v1_0` intactas con badge `V1.0.0` | `VERIFIED` |
| Dashboard V1.1 y paquete `visual-audit.zip` completo sin credenciales | `dashboard_api.py`, `chart_export.py`, `static/js/app.js`, `static/js/charts.js`, `static/index.html` (verificado en HTTP vivo + `node --check` + `pytest`) | `IMPLEMENTED_AND_TESTED` |

---

## 2. Resultado de Base Histórica Preservada (`bt_high_fidelity_v1_0` / `bt_20261206_132049_c2b240`)

Las corridas V1.0 del 2026-12-06 permanecen intactas (`17` operaciones cerradas, `-406.66 USD`, capital final `9,593.34 USD`) y se visualizan en el dashboard V1.1 etiquetadas explícitamente como `V1.0.0` con soporte de embudo retrocompatible, auditoría de excursiones y exportación `visual-audit.zip` (`44` archivos).  
**Política de verificación**: No se ejecutaron nuevos backtests completos ni simulaciones históricas de rentabilidad durante el desarrollo de V1.1; dicha evaluación queda reservada al propietario desde el dashboard.

---

## 3. Verificación de Seguridad

- Sin credenciales en código, configuraciones ni paquetes ZIP (`auth_users` y `auth_sessions` excluidas).
- `operational_mode = "MONITOR_ONLY"`, `trade_mode != 0` rechazado y `RealMT5Gateway` bloqueado en `BACKTEST`.
- `NanoMachineGun` y las carpetas `data/history` / `data/backtests/bt_*` V1.0 sin alteraciones.
