# Arquitectura Técnica — NanoLiquidity V1.1

## 1. Principio de Motor Único y Paridad Causal
`NanoLiquidityEngine` ([engine.py](file:///C:/NanoLabs/NanoLiquidity/nanoliquidity/engine.py)) concentra íntegramente las estrategias (`strategy_liquidity.py`, `strategy_orb.py`), evaluación de liquidez (`liquidity.py`), riesgo y TP fijo 4R (`risk.py`), ejecución/reconciliación (`execution.py`) y contabilidad (`accounting.py`). Los modos operativos se aíslan mediante adaptadores sin lógica estratégica:

| Adaptador / Componente | Live / Monitor (`MONITOR_ONLY`, `DEMO_ORDERS`) | Backtest (`BACKTEST`) |
|---|---|---|
| Reloj (`clock.py`) | `RealClock` (UTC del sistema) | `SimulatedClock` (avance discreto estricto) |
| Planificador de eventos (`parity.py`) | Ciclo real MT5 | `ChronologicalEventPlanner` (min-heap `BAR_CLOSE`, `ORB`, `ROLLOVER`, `NEWS`, `PENDING_ARRIVAL`) |
| Gateway Broker (`mt5_gateway.py` / `virtual_broker.py`) | `RealMT5Gateway` | `VirtualBrokerGateway` (prohibido `RealMT5Gateway` en `BACKTEST`) |
| Fuente de precios / calendario | MT5 + `EconomicCalendarService` | `HistoryWarehouse` Parquet (M1/M5/M15/H1, ticks Bid/Ask, calendario histórico USD) |
| Persistencia (`db.py`) | `data/nanoliquidity.sqlite3` | `data/backtests/<run_id>/run.sqlite3` (corridas previas V1.0 protegidas con `read_only=True`) |

---

## 2. Ciclo de Vida Milisegundo y Excursiones (`virtual_broker.py` + `execution.py`)

```mermaid
flowchart LR
    S["Señal cerrada M1<br/>(signal_time_msc)"] --> R["order_send<br/>(request_time_msc)"]
    R -->|latency_ms > 0| P["Cola pending_orders<br/>retcode=10008 (PENDING_FILL)"]
    R -->|latency_ms == 0| F["Fill Bid/Ask + slippage<br/>(fill_time_msc)"]
    P -->|advance_to >= arrival_msc| F
    F --> A["SL/TP activos desde<br/>sl_tp_active_from_msc + 1ms"]
    A --> T["Ticks / OHLC causales:<br/>MFE, MAE e hitos 0.5R..4.0R"]
    T --> C["Cierre VERIFIED / OHLC<br/>(close_time_msc)"]
```

- **Protección post-fill sin ampliar SL**: ante fills con deslizamiento adverso en `DEMO_ORDERS` o `VirtualBrokerGateway`, `ExecutionManager._verify_and_remediate_post_fill` recalcula riesgo y RR reales; si el riesgo excede `USD 25.00` ejecuta cierre correctivo (`CORRECTIVE_RISK_EXCEEDED`), y si solo cae el RR (`< 4.0R`) intenta reajustar TP (`_recompute_tp_for_4r_within_target`) únicamente dentro de la liquidez ya validada sin tocar el SL.

---

## 3. Módulo de Almacén Histórico, Auditoría y Dashboard

- **`history_downloader.py`**: almacena velas (`H1`, `M15`, `M5`, `M1`), ticks Bid/Ask reales en Parquet particionado mensual, catálogo de especificaciones y calendario económico; `_detect_df_bar_gaps` distingue discontinuidades reales (`DATA_MISSING_GAP`) de cierres anticipados US (`>= 12:45 NY`) y feriados completos.
- **`accounting.py`**: calcula tablas de excursiones (`compute_excursion_audit` con hitos `0.5R..4.0R`, muestras verificadas vs legacy y cierres `<60s`), embudos duales único-setup / eventos (`compute_funnel_report`), inspección de setups (`get_setup_detail`) e inferencia compatible de códigos `RejectionCode` sobre bases V1.0 de solo lectura.
- **`backtest.py` & `chart_export.py`**: clasifican cada jornada (`COMPLETO`, `SIN_OPERACIONES`, `PARCIAL`, `DOMINGO_APERTURA`, `FERIADO_SIN_SESION`, `EXCLUIDO_FALTA_DATOS` + `denominator_policy`), soportan pausa/reanudación con checkpoints que preservan órdenes pendientes y excursiones parciales, y generan paquetes `visual_audit.zip` + PNGs auditables con `engine_version` explícita (`1.0.0` / `1.1.0`).
- **`dashboard_api.py` & `static/`**: FastAPI + WebSocket `/ws/live` + autenticación PBKDF2-HMAC-SHA256 y CSRF, interfaz 100% en español bajo el estándar NanoLabs Theme 2, gráficos interactivos Lightweight Charts (`index.html`, `app.js`, `charts.js`), embudo filtrable e inspector de setups.
