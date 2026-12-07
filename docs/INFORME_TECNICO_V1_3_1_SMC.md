# NanoLiquidity V1.3.1 — Informe Técnico de Corrección Técnica y Causal SMC / ICT

**Fecha:** 2026-12-07  
**Versión del motor (`ENGINE_VERSION`):** `1.3.1`  
**Repositorio:** `C:\NanoLabs\NanoLiquidity`  
**Punto de restauración previo (V1.2 + investigación):** commit `a0472b3e6f507d8f054d6b9bdca76e6fccc693d5` (`tag: restore-v1.3-baseline`, `tag: restore-v1.2-e8d3f97`)  
**Modo operativo configurado (`config.json`):** `MONITOR_ONLY` (`NanoMachineGun` sin modificar)

---

## 1. Alcance de la Corrección V1.3.1

V1.3.1 resuelve los cinco defectos técnicos y causales detectados en la auditoría externa de NanoLiquidity V1.3.0 sobre las modalidades SMC/ICT (`SMC_REVERSAL_ICT2022` y `SMC_CONTINUATION_BOS_OB_FVG` en `XAUUSD` y `NAS100`), sin alterar la filosofía estratégica, sin agregar indicadores, sin optimizar parámetros y sin crear nuevas modalidades.

---

## 2. Resumen Técnico de los Cinco Defectos Resueltos

### 2.1 Error crítico: liquidez objetivo alcanzada antes del fill (`limit` pendiente)
- **Separación de responsabilidades broker/estrategia:** `VirtualBrokerGateway` permanece puramente mecánico mediante `next_price_watch_utc(watches, horizon_utc)`, que identifica el instante exacto (tick real Bid/Ask o apertura gapeada OHLC) en que se cruza `TP`, `SL` o `limit`, y `_tick_step_cap` para procesar cotizaciones secuenciales con timestamp idéntico en milisegundos sin adelantar el resto del mismo milisegundo.
- **Orden causal en `VirtualBrokerGateway.advance_to` / `_process_limit_orders_step`:** en cada paso temporal se evalúa estrictamente `EXPIRY (t >= exp_msc, searchsorted side="left") -> PENDING_CANCEL -> LIMIT FILL`.
- **Planificador y motor:** `ChronologicalEventPlanner` (`nanoliquidity/parity.py`) incorpora prioridades `"ORDER_CANCEL": 8` y `"PRICE_WATCH": 9` junto a `peek_next_timestamp()`. `BacktestRunner.run` (`nanoliquidity/backtest.py`) pre-evalúa cancelaciones justo antes de límites de `NEWS_BLOCK_START`, `WEEKLY_CLOSE`, `ORB_CUTOFF` y `SMC_WINDOW_END`. `NanoLiquidityEngine.run_once` (`nanoliquidity/engine.py`) calcula `cal_holidays` y ejecuta `_cancel_stale_smc_orders` temprano aun si el feed falla o se alcanza el objetivo TP, invalidación por SL/extremo, noticia, expiración o cierre de ventana NAS100 (`check_smc_trading_window`).
- **Carrera de latencia con broker real (`nanoliquidity/execution.py`):** en `ExecutionManager.cancel_pending_limit_order`, `TRADE_ACTION_REMOVE` contra un terminal MT5 real no es atómico respecto a un fill ocurrido en tránsito por latencia de red/ejecución. La función documenta explícitamente dicha carrera, maneja `retcode == 10008` ("Cancelación pendiente confirmación broker") y verifica `positions_get()` y `history_deals_get()` **antes** de marcar la orden como `'CANCELLED'`, evitando sobrescribir como cancelada una orden que sí alcanzó a ejecutarse.

### 2.2 Error crítico: SL ignorado en vela OHLC del fill, ambigüedad y Spread Ask / MFE-MAE
- **Evaluación intra-vela conservadora (`_evaluate_entry_bar_ohlc` en `nanoliquidity/virtual_broker.py`):** cuando el llenado pasivo ocurre por respaldo OHLC M1 (sin ticks reales), la propia vela de entrada se evalúa de inmediato:
  - Si el `SL` fue tocado o atravesado en apertura gapeada (`b.low <= SL` en BUY, o `Ask = Bid + spread_px >= SL` en SELL), cierra conservadoramente en `SL` dentro de esa vela (`reason_code=4`) con notas `FILL_AND_SL_SAME_BAR_OHLC` o `AMBIGUOUS_FILL_SL_TP_SAME_BAR_OHLC`.
  - Si `TP` es alcanzado en esa vela sin `close` confirmando `TP` (`close < TP` en BUY o `close_ask > TP` en SELL), no asume TP posterior al fill y registra `AMBIGUOUS_FILL_TP_SAME_BAR_OHLC`.
  - `_check_ohlc_ambiguity_and_mark` omite `entry_bar_open_time` para no re-evaluar ni doble-contar la vela del fill y reconstruye `Ask = Bid + sp_px` (`b.spread * spec.point` o fallback `10 * spec.trade_tick_size`) para `SL`, `TP`, gaps y excursiones en posiciones `SELL`.
- **Integridad de excursiones y certificación:** `_update_excursion_from_ticks` preserva `coverage="ESTIMADA_OHLC_M1"` sin sobrescribir fills OHLC como `"VERIFICADA_TICK"`, marca `position_certification = "UNVERIFIABLE"` en respaldo OHLC y excluye movimientos previos al llenado del cálculo post-fill de `MFE` y `MAE`.

### 2.3 Error crítico: FVG entre velas no consecutivas y gaps de apertura
- `detect_fvgs_in_bars` (`nanoliquidity/smc_core.py`) exige velas cerradas con `Timeframe`, OHLC positivo/finito válido (`_is_valid_ohlc_bar`) y continuidad temporal estricta (`b2.open_time == b1.close_time` y `b3.open_time == b2.close_time`), rechazando cualquier falso FVG originado sobre saltos horarios, fines de semana o cierres anticipados.
- `detect_opening_gaps_in_bars` (`OpeningGap`) registra por separado gaps de apertura reales cuando existe salto temporal o de precio.

### 2.4 Desviaciones estratégicas SMC (`nanoliquidity/strategy_smc.py`)
- **Reversal estricto con `MSS`:** `SMC_REVERSAL_ICT2022` acepta únicamente eventos con `e.kind == "MSS" and e.is_displacement`, rechazando `BOS` de continuación y `CHoCH` débiles.
- **Vínculo causal del FVG:** `_find_first_associated_fvg` exige conexión causal demostrable con la vela impulsora (`be.break_bar_open_utc in (bar1, bar2, bar3)`) y desplazamiento válido, registrando `(bar1_open_utc, bar2_open_utc, bar3_open_utc)` y `associated_break_id`.
- **Continuation con `OB` obligatorio:** `SMC_CONTINUATION_BOS_OB_FVG` requiere Order Block válido (`ob is not None`, rechazando con `NO_VALID_SMC_ZONE` si falta); si existe solapamiento `OB ∩ FVG` usa su punto medio, y si no hay solapamiento conserva la regla de entrada al 50% del FVG verificando presencia de un `OB` válido.
- **Procesamiento cronológico por lotes:** `process_closed_bars` evalúa `new_m5_bars` barra por barra con caché incremental HTF (`H4/H1/M15` hasta `b5.close_time`) y actualización secuencial de zonas, bloqueando órdenes ya expiradas tras retraso/reinicio (`SETUP_EXPIRED` / `PENDING_ORDER_EXPIRED`) y evitando reutilizar zonas mitigadas. Para rendimiento determinista sin cambiar lógica, incorpora fast-path en memoria `_last_tf_sig` cuando ninguna vela cerrada cambió y caché `_MQL5_SESS_CACHE` (TTL 30s) en `_read_mql5_session_close`.

### 2.5 Discrepancia en verificación de integridad histórica (`nanoliquidity/history_downloader.py`)
- `_compute_joint_window` (usado en `rebuild_coverage_and_integrity` y `get_cached_coverage`) inspecciona `gaps` y `integrity_summary`, separando ventana **nominal** (`nominal_start_utc`, `nominal_end_utc`, `nominal_days`) de **verificabilidad efectiva continua** (`effectively_verifiable`, `verifiable_status` en `VERIFICADA_CONTINUA` / `NOMINAL_CON_DISCONTINUIDADES` / `NO_VERIFICABLE`, `internal_discontinuities_count`, `largest_continuous_verifiable_segment` y `reason`). El frontend (`static/js/app.js`) expone estos estados explícitamente en Backtesting.

---

## 3. Verificación Automatizada, Navegador Independiente y Restricciones

### 3.1 Suite de pruebas (`pytest`) y validación sintáctica
- Pruebas agregadas en `tests/test_v13_1_fixes.py` (8 casos cubriendo BUY/SELL tp-before-fill con ticks intra-minuto y mismo-ms, carrera de cancelación con latencia/expiración/noticias/fin de ventana, OHLC entry-bar SL/TP/ambigüedad/gap/spread-Ask/excursiones, rechazo de FVGs no consecutivos y gaps de apertura, fidelidad SMC MSS/BOS/FVG causal/OB obligatorio/lote cronológico, y ventana nominal vs verificable con discontinuidades).
- Corrección en `tests/test_v13_smc.py` para construir una tendencia previa `BULLISH` verificable con `BOS BUY` antes del `MSS SELL` en el caso sintético de simetría `SELL`.
- Corrección de versión esperada (`ENGINE_VERSION == "1.3.1"`) en `tests/test_v11_comprehensive.py` y actualización de `config.json` y `config.example.json` a `1.3.1`.
- Validación sintáctica JS (`node --check static/js/charts.js`, `node --check static/js/app.js`): código de salida `0` sin errores.

### 3.2 Auditoría en instancia independiente de Chromium vía CDP
- Se lanzó una instancia **independiente** de `chrome.exe` (`--headless=new` con `--user-data-dir` temporal y puerto `--remote-debugging-port=9235`, sin depender de `DevToolsActivePort` del navegador principal) apuntando al servidor de vista previa aislado (`127.0.0.1:8783`, dataset sintético `bt_v13_preview`).
- Flujo validado con **0 errores de consola y 0 excepciones JS**:
  1. Autenticación y carga de `Inicio` (`docs/screenshots_v1_3/v13_1_overview.png`).
  2. `Gráficos` (`XAUUSD`, `M5`, `XAUUSD_SMC_CONTINUATION`, canvas `[1000, 490]`): `docs/screenshots_v1_3/v13_1_charts_smc.png`.
  3. `Backtesting` (cobertura nominal/verificable y embudo SMC): `docs/screenshots_v1_3/v13_1_backtest_overview.png`.
  4. `Replay histórico` de operación SMC Continuation `#10001` (`3001.95 -> 3033.39`, `RR 7.78R`, `MFE / MAE (ESTIMADA_OHLC_M1)`, canvas `[954, 490]`): `docs/screenshots_v1_3/v13_1_trade_replay.png`.
  5. Cambio a modo oscuro (`Tema Oscuro`): `docs/screenshots_v1_3/v13_1_dark_replay.png`.

### 3.3 Aspectos NO ejecutados por restricción explícita
- No se ejecutaron backtests completos de rentabilidad multi-anuales ni optimización de parámetros.
- No se habilitó `DEMO_ORDERS` ni `LIVE` en `config.json` (`operational_mode` permanece en `MONITOR_ONLY`), ni se modificó `NanoMachineGun`.
