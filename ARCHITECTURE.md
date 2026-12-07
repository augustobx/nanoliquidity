# Arquitectura Técnica — NanoLiquidity V1.2

## 1. Principio de Motor Único y Paridad Causal
`NanoLiquidityEngine` ([engine.py](file:///C:/NanoLabs/NanoLiquidity/nanoliquidity/engine.py)) concentra íntegramente las estrategias (`strategy_liquidity.py`, `strategy_orb.py`), evaluación de liquidez (`liquidity.py`), riesgo y TP fijo 4R (`risk.py`), ejecución/reconciliación (`execution.py`) y contabilidad (`accounting.py`). Los modos operativos se aíslan mediante adaptadores sin lógica estratégica:

| Adaptador / Componente | Live / Monitor (`MONITOR_ONLY`, `DEMO_ORDERS`) | Backtest (`BACKTEST`) |
|---|---|---|
| Reloj (`clock.py`) | `RealClock` (UTC del sistema) | `VirtualClock` (avance discreto estricto) |
| Planificador de eventos (`parity.py`) | `RuntimeEventAdapter` sobre ciclo real MT5 | `ChronologicalEventPlanner` (min-heap `H1`/`M15`/`M5`/`M1`, `ORB_CUTOFF`, `NY_ROLLOVER`, `NEWS`, `PENDING_ARRIVAL`) |
| Gateway Broker (`mt5_gateway.py` / `virtual_broker.py`) | `RealMT5Gateway` | `VirtualBrokerGateway` (prohibido `RealMT5Gateway` en `BACKTEST`) |
| Fuente de precios / calendario | MT5 + `EconomicCalendarService` | `HistoryWarehouse` Parquet (M1/M5/M15/H1, ticks Bid/Ask, calendario histórico USD) |
| Persistencia (`db.py`) | `data/nanoliquidity.sqlite3` | `data/backtests/<run_id>/run.sqlite3` (corridas previas V1.0/V1.1 protegidas con `read_only=True`) |

---

## 2. Causalidad Milisegundo y Mismo Milisegundo (`virtual_broker.py` + `parity.py`)

```mermaid
flowchart LR
    S["Señal cerrada M1<br/>(signal_time_msc)"] --> R["order_send<br/>(request_time_msc)"]
    R -->|latency_ms > 0| P["Cola pending_orders<br/>retcode=10008 (PENDING_FILL)"]
    R -->|latency_ms == 0| F["Fill Bid/Ask + slippage<br/>(fill_time_msc, fill_tick_seq)"]
    P -->|advance_to >= arrival_msc| F
    F --> A["Evaluación causal por índice:<br/>i0 = max(ms_left, last_tick_idx + 1)"]
    A --> T["Mismo ms distinto evalúa<br/>MFE, MAE e hitos 0.5R..4.0R"]
    T --> C["Cierre VERIFIED / OHLC<br/>(close_time_msc)"]
```

- **Causalidad en ticks con mismo milisegundo**: en V1.2 `_execute_market_fill` registra `fill_tick_seq` y `_process_position_ticks` avanza con `last_tick_idx` (`i0 = max(ms_left, last_idx + 1)` manteniendo `time_msc >= fill_ms`), evitando saltar ticks legítimos que comparten exactamente el mismo milisegundo en el feed real de Pepperstone (`21` casos reales verificados en `XAUUSD`).
- **Optimización limpia de rendimiento (`RuntimeEventAdapter`)**: evita recalcular estructura completa en ticks sin cierre de vela ni setups/posiciones activas, preservando al 100% los resultados deterministas y trazas de paridad.

---

## 3. Almacén Histórico, Auditoría Vectorizada y Dashboard

- **`history_downloader.py`**: `_classify_discontinuity_reason` exige respaldo verificable en calendario o cierres anticipados explícitos de símbolo (`us_known_early_close_ny`) y clasifica cualquier pausa sin respaldo como `UNVERIFIABLE_CLOSURE` en lugar de suponer feriados; `_audit_symbol_ticks` ejecuta auditoría vectorizada NumPy separando `same_ms_distinct` de `exact_duplicates` y validando cobertura contra velas `M1`; `bar_first_gaps` evita que micro-huecos de ticks oculten discontinuidades OHLC.
- **`accounting.py` & `backtest.py`**: incorporan `compute_extended_breakdowns` (dirección, tipo de setup, nivel origen, sesión, día, mes y distancia SL), aislamiento por defecto de calentamiento en `compute_funnel_report` con `gold_funnel` + `nasdaq_funnel` separados, y `get_backtest_setup_chart` para reconstrucción gráfica de setups rechazados/invalidados.
- **`dashboard_api.py`, `chart_export.py` & `static/`**: FastAPI + WebSocket `/ws/live` + autenticación PBKDF2-HMAC-SHA256 y CSRF; capas conmutables en `charts.js` (`PDH/PDL`, `Swings M15`, `Zonas EQH/EQL`, `Consumidos/Expirados`, `OR`, `Pivotes 2+2`, `Setups`) con instancias independientes por contenedor DOM (`financialCharts[containerId]`), inspector y modal gráfico de setups rechazados (`GET /api/backtest/runs/{run_id}/setups/{setup_id}/chart`), exportaciones PNG y `visual-audit.zip` completo sin credenciales.
