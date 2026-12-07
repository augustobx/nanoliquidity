# NanoLiquidity V1.3.0 — Informe Técnico SMC / ICT Structural Trading (Experimental)

**Fecha:** 2026-12-07  
**Repositorio:** `C:\NanoLabs\NanoLiquidity`  
**Punto de restauración previo (V1.2 + investigación cuantitativa):** commit `a0472b3e6f507d8f054d6b9bdca76e6fccc693d5` (`tag: restore-v1.3-baseline`, `tag: restore-v1.2-e8d3f97`)  
**Estado operativo configurado (`config.json`):** `MONITOR_ONLY` (`NanoMachineGun` sin modificar)

---

## 1. Arquitectura de Motor Único y Modelos Incorporados

NanoLiquidity V1.3.0 conserva íntegramente el **núcleo ejecutable único (`NanoLiquidityEngine`)** compartido entre `BACKTEST`, `MONITOR_ONLY` y `DEMO_ORDERS`, agregando dos modelos estructurales experimentales en paralelo sobre **XAUUSD** y **NAS100**:

| Modalidad (`ModalityId`) | Símbolo | Magic | Familia estratégica | Método TP / RR mínimo neto |
| :--- | :--- | :--- | :--- | :--- |
| `XAUUSD_SMC_REVERSAL` | `XAUUSD` | `26130101` | `SMC_REVERSAL_ICT2022` | `STRUCTURAL_SMC` (`>= 2.0R`) |
| `XAUUSD_SMC_CONTINUATION` | `XAUUSD` | `26130102` | `SMC_CONTINUATION_BOS_OB_FVG` | `STRUCTURAL_SMC` (`>= 2.0R`) |
| `NAS100_SMC_REVERSAL` | `NAS100` | `26130103` | `SMC_REVERSAL_ICT2022` | `STRUCTURAL_SMC` (`>= 2.0R`) |
| `NAS100_SMC_CONTINUATION` | `NAS100` | `26130104` | `SMC_CONTINUATION_BOS_OB_FVG` | `STRUCTURAL_SMC` (`>= 2.0R`) |

Las modalidades previas V1.2 (`GOLD_LIQUIDITY_TREND`, `GOLD_LIQUIDITY_FREE`, `NASDAQ_OPENING_RANGE`) permanecen intactas con `FIXED_4R` y `min_net_rr = 4.0`.

---

## 2. Separación entre Conceptos de Fuentes y Reglas Experimentales V1.3

### 2.1 Conceptos tomados de fuentes de referencia
- **ICT Mentorship 2022:** barrido de liquidez externa (*liquidity sweep*), cambio de estructura (*Market Structure Shift*, MSS), desplazamiento direccional, *Fair Value Gap* (FVG) de 3 velas cerradas, entrada pasiva durante retroceso (*BUY_LIMIT* / *SELL_LIMIT*) y objetivo hacia liquidez externa contraria (*Draw on Liquidity*).
- **Oukhouya, Noureddine & Imad (2026), *Informatica* Vol. 50, No. 13:** definición formal causal de pivotes, Order Blocks definidos por cuerpo de la última vela contraria previa al impulso (conservando extremos de mecha para auditoría e invalidación), diferenciación entre `BOS` (continuación tendencial) y `CHoCH`/`MSS` (quiebre contratendencia), y contexto `Premium / Discount / OTE` sobre el rango estructural (*Dealing Range*).
- **Exclusiones explícitas:** no se incorporaron modelos de Machine Learning calibrado ni asignación por Programación Lineal; todo el dimensionamiento sigue reglas deterministas de presupuesto y riesgo de NanoLiquidity.

### 2.2 Reglas y parámetros experimentales propios de NanoLiquidity V1.3 (`config.json -> strategy_smc`)
Todos los parámetros iniciales están congelados en `config.json` sin optimización retrospectiva:
- `atr_period`: `14` (ATR causal de Wilder sobre velas cerradas).
- `displacement_min_atr`: `1.0` (`|close - open| / ATR >= 1.0` y cierre coherente con la dirección).
- `pivot_left`: `2`, `pivot_right`: `2` (confirmación estricta en `bars[i + 2].close_time`, cero lookahead).
- `min_net_rr`: `2.0` (RR neto luego de spread, comisión round-trip, buffer de slippage y swap predecible; sin límite superior artificial de `4.0R`).
- `reversal_sweep_to_mss_bars`: `6` velas M5; `mss_to_fvg_bars`: `3` velas M5; `bos_to_fvg_bars`: `3` velas M5.
- `limit_expiry_m5_bars`: `12` velas M5 (60 minutos TTL desde emisión de orden pendiente).
- `zone_ttl_hours`: `24` horas para zonas FVG y OB.
- `fvg_entry_ratio`: `0.5` (punto medio del FVG; en Continuation se prioriza el punto medio de la intersección `OB ∩ FVG` si existe solapamiento).
- `nas100_entry_start_ny`: `"09:30"`, `nas100_entry_end_ny`: `"16:00"` (respetando feriados y cierres tempranos USA como `13:15 NY`, sin forzar el cierre de posiciones ya abiertas al finalizar la ventana).

---

## 3. Módulos Implementados y Cambios Técnicos Clave

- **`nanoliquidity/smc_core.py`:** construcción causal de `H4` desde `H1` cerradas (`build_causal_h4_bars`), ATR causal (`compute_causal_atr`), desplazamiento (`evaluate_displacement`), análisis estructural (`HH/HL/LH/LL`, `BOS/CHoCH/MSS`, `StructureBias`), FVG de 3 velas disponible estrictamente al cierre de la tercera vela (`detect_fvgs_in_bars`), Order Blocks por cuerpo + mechas con disponibilidad diferida a la confirmación (`detect_order_block_for_break`), `DealingRange` (`Equilibrium 50%`, `Discount`, `Premium`, `OTE 62%-79%`) y máquina de ciclo de vida de zonas (`FORMING -> AVAILABLE -> PARTIALLY_MITIGATED -> MITIGATED / INVALIDATED / EXPIRED`).
- **`nanoliquidity/strategy_smc.py`:** motor unificado `SMCStrategyEngine` para `SMC_REVERSAL_ICT2022` y `SMC_CONTINUATION_BOS_OB_FVG` en `XAUUSD` y `NAS100`, con checklists paso a paso y seguimiento de estado sin reutilización de niveles ni zonas mitigadas.
- **`nanoliquidity/liquidity.py` y `strategy_liquidity.py`:** portado de mejoras causales de `research`: expiración estricta (`expires_at_utc`) verificada en `evaluate_causal_sweep` y escáneres, etiquetado `M15_STRUCTURE` como `INTERNAL`, ventana máxima de `4 días` / `96h` TTL para `PDH/PDL` con expiración automática de días previos superados, y pivotes externos `H1`/`H4` separados de la operativa V1.2 Oro.
- **`nanoliquidity/virtual_broker.py`:** soporte completo para órdenes pendientes `TRADE_ACTION_PENDING` (`action=5`, `BUY_LIMIT=2`, `SELL_LIMIT=3`) y `TRADE_ACTION_REMOVE` (`action=8`), rechazo `retcode=10015` si el precio ya cruzó el límite al emitir, ejecución pasiva con ticks reales Bid/Ask o respaldo OHLC conservador (incluyendo llenado conservador en apertura gapeada), expiración por `expiration`, y **corrección de gap-through-SL en fallback OHLC M1** (`_check_ohlc_ambiguity_and_mark`) para cerrar al precio de apertura gapeado cuando la vela abre más allá del SL.
- **`nanoliquidity/risk.py`, `execution.py`, `db.py` y `engine.py`:** reservas atómicas contabilizando órdenes pendientes `LIMIT` dentro de los límites globales (`<= 3` operaciones/reservas, `<= $75` exposición simultánea, `<= $25` por operación, `<= $100` pérdida diaria, `<= 1` por modalidad), liberación automática al cancelar/expirar, cancelación por noticia/objetivo consumido/cierre semanal (`_cancel_stale_smc_orders`), migración DB v3 (`smc_zones`, `smc_events`, columnas en `orders`, `positions`, `liquidity_levels`), y aislamiento cuando V1.2 Oro está deshabilitado.
- **`nanoliquidity/backtest.py`, `accounting.py`, `parity.py`, `dashboard_api.py`, `chart_export.py`, `static/js/charts.js`, `static/js/app.js`:**
  - Corrección en `_seed_historical_calendar` (`apply_news_filter=False` inicializa `news_health='OK'` con `FILTER_DISABLED`), corrección de `dealing_range_ctx` en `get_backtest_trade_chart`, añadido de `BAR_CLOSE_H4` y de `smc_core.py` + `strategy_smc.py` a `STRATEGIC_MODULES` (`parity.py`).
  - Nuevos endpoints/exportaciones `/api/orders`, CSV `orders`, CSV `smc_zones`, embudo dedicado `smc_funnel` (barridos, BOS, MSS, desplazamientos, FVG, OB, setups, órdenes pendientes/ejecutadas/expiradas/canceladas, TP, SL, cierres de seguridad) y renders PNG en tema claro (`#FFFFFF`) con texto negro (`#0A0D14`).

---

## 4. Verificación Realizada y Alcance Exacto

### 4.1 Pruebas automatizadas ejecutadas (`pytest`)
Comando ejecutado tras el último cambio de código: `python -m pytest -v`
- **Resultado total:** **57 passed, 0 failed, 0 skipped** en `92.21s`.
  - **43 tests de regresión V1.0–V1.2 y causalidad cuantitativa:** todos aprobados (incluyendo paridad `Demo Trace vs Virtual Replay` con 8 módulos estratégicos verificados por hash SHA-256).
  - **14 tests nuevos V1.3 SMC (`tests/test_v13_smc.py`):** todos aprobados, cubriendo FVG alcista/bajista y bloqueo previo a vela 3, OB cuerpo/mecha con disponibilidad diferida, BOS vs CHoCH vs MSS y exclusión de ruptura por mecha, desplazamiento ATR (`>= 1.0` y dirección coherente), Dealing Range (Premium/Discount/OTE), mitigación y no reutilización, invalidación de zonas y setup (`SETUP_EXTREME_INVALIDATED`), expiraciones de zona/setup/`PDH-PDL`, simetría estricta BUY/SELL en `XAUUSD` y `NAS100` para Reversal y Continuation, Broker Virtual (llenado pasivo limit, expiración, rechazo `10015`, gap en limit y gap en SL), TP estructural `2.5R` / `4R` / `> 4R`, rechazo `RR_BELOW_2`, reserva de riesgo y liberación tras cancelación limit, cero lookahead en H4/H1/M5/FVG, ventanas `09:30–16:00 NY` / feriados / early close en NAS100 sin cerrar posiciones abiertas, y corrida backtest determinista + exportaciones CSV/ZIP + `/api/orders`.

### 4.2 Verificación sintáctica frontend y exportaciones visuales PNG
- `node --check static/js/charts.js` y `node --check static/js/app.js`: ambos finalizados sin errores de sintaxis (`exit code 0`).
- Generación y verificación visual de gráficos PNG en tema claro / texto negro desde `bt_v13_preview` (`nanoliquidity/chart_export.py`):
  - `docs/screenshots_v1_3/v13_smc_trade_M15.png` (140,346 bytes)
  - `docs/screenshots_v1_3/v13_smc_trade_M5.png` (180,371 bytes)
  - `docs/screenshots_v1_3/v13_smc_trade_M1.png` (183,746 bytes)

### 4.3 Limitaciones y aspectos NO verificados en esta entrega
1. **Verificación interactiva en navegador Chrome real:** se intentó validar el dashboard en `http://127.0.0.1:8783` mediante el subagente de navegador, pero **no pudo conectarse a Chrome** porque no existía `DevToolsActivePort` en el host (`C:\Users\abasq\AppData\Local\Google\Chrome\User Data\DevToolsActivePort` no encontrado). Queda pendiente únicamente esa inspección visual interactiva en vivo cuando Chrome tenga la depuración remota activa.
2. **Rentabilidad histórica y optimización:** en cumplimiento estricto de las restricciones del proyecto, **no se ejecutaron backtests completos multi-anuales de rentabilidad ni barridos de optimización**. Los resultados sintéticos de prueba validan únicamente causalidad, simetría, ejecución mecánica y paridad estructural.
3. **Ejecución en vivo contra Pepperstone MT5:** no se habilitaron ni enviaron órdenes `DEMO_ORDERS` ni `LIVE` contra terminal MT5 en vivo; `config.json` se mantiene en `MONITOR_ONLY`.
