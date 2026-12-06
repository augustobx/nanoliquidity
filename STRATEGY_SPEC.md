# Especificación Estratégica — NanoLiquidity V1.1 (`engine_version = 1.1.0`)

Todas las reglas operan exclusivamente sobre **velas cerradas** confirmadas, **sin repintado** y con **un único motor estratégico compartido** entre `BACKTEST`, `MONITOR_ONLY` y `DEMO_ORDERS`. El modo `LIVE` permanece deshabilitado.

---

## 1. Modalidades y Presupuesto Compartido

| Modalidad | Símbolo | Magic Number | Motor | Filtro H1 |
|---|---|---|---|---|
| `GOLD_LIQUIDITY_TREND` (V1) | `XAUUSD` | `26120101` | Motor A (`LiquidityHunterEngine`) | Obligatorio (`ALCISTA`→BUY, `BAJISTA`→SELL) |
| `GOLD_LIQUIDITY_FREE` (V2) | `XAUUSD` | `26120102` | Motor A (`LiquidityHunterEngine`) | Omitido en ejecución (registrado en auditoría) |
| `NASDAQ_OPENING_RANGE` (V3) | `NAS100` | `26120103` | Motor B (`NasdaqORBEngine`) | Sin filtro H1; ventana `09:30–11:00 NY` |

- **Riesgo máximo por operación**: `USD 25.00`.
- **Presupuesto diario y exposición simultánea**: pérdida diaria máxima `USD 100.00` (`daily_loss_budget_usd`, corte `00:00 America/Argentina/Buenos_Aires`) y exposición simultánea máxima `USD 75.00` (`max_simultaneous_exposure_usd`, máx. 3 posiciones simultáneas de hasta USD 25), con prioridad alternada entre `V1` y `V2` en señales simultáneas de oro.
- **TP Operativo Fijo `4.0R` neto**: toda operación aprobada valida que el nivel de liquidez `AVAILABLE` más cercano en dirección del trade ofrezca espacio neto `>= 4.00R` descontando spread, buffer de deslizamiento, comisión ida/vuelta y swap previsible (`predictable_swap_days = 1`), y fija el Take Profit exactamente en **`4.00R` netos** (`tp_method = "FIXED_4R"`).

---

## 2. Motor A — XAUUSD V1.1 (`LiquidityHunterEngine`)

1. **Niveles monitoreados (`liquidity.py`)**: `PDH/PDL` y rangos de sesiones `ASIA` (`18:00–02:00 NY`), `LONDRES` (`08:00–12:00 Europe/London`) y `NUEVA_YORK` (`08:00–13:30 NY`), consolidados a `level_consolidate_ticks`.
   - Ciclo de vida estricto: `AVAILABLE -> TOUCHED -> SWEPT -> CONSUMED / INVALIDATED / EXPIRED` (prioridad `INVALIDATED > CONSUMED > EXPIRED > SWEPT > TOUCHED > AVAILABLE > FORMING`).
2. **Detección causal de barrido M5 (`evaluate_causal_sweep`)**:
   - Exige cruce real y verificable respecto a la barra previa (`NORMAL_CROSS` o `GAP_THROUGH`).
   - `TOUCH_ONLY` (toque exacto sin cruce `>= 1 tick`), `ALREADY_BEYOND` (ya venía más allá del nivel sin cruce causal) y `NO_CROSS` quedan rechazados y el nivel consumido en `ALREADY_BEYOND` no se reactiva retroactivamente.
3. **Recuperación M5 (`RECLAIM_CONFIRMED`)**:
   - El precio debe cerrar nuevamente del lado válido del nivel (`close > level` en BUY, `close < level` en SELL) en la misma vela del barrido o dentro de las siguientes `reclaim_max_m5_bars = 3` velas M5; de lo contrario expira (`RECLAIM_TIMEOUT`).
   - Si una vela posterior rompe el extremo del barrido antes de confirmar, el setup queda invalidado (`SWEEP_EXTREME_INVALIDATED`).
4. **Confirmación estructural M1 `2+2` (`WAITING_CONFIRMATION -> CONFIRMATION_DETECTED`)**:
   - Reemplaza al antiguo MSS M5 + retesteo M1 de V1.0.
   - Dentro de los **`confirmation_window_minutes = 15`** posteriores al cierre del reclaim M5, se busca un pivote estructural M1 `2+2` (`HIGH` para BUY, `LOW` para SELL) formado cronológicamente desde el tramo del barrido (`bar_open_time >= sweep_bar.open_time`), confirmado al cierre de la barra señal (`confirmed_at_utc <= m1.close_time`), **y no roto por ninguna vela M1 previa** (evita confirmaciones retroactivas).
   - El gatillo ocurre al cierre de la primera vela M1 posterior que rompe el nivel del pivote (`m1.close > pivot` en BUY, `m1.close < pivot` en SELL).
5. **Stop Loss y spread Ask**:
   - Calculado a partir de `sweep_extreme` + `sl_buffer_ticks`; en `SELL` suma obligatoriamente el `observed_spread_px` Ask estimado. Todo el desglose queda guardado en `sl_audit`.

---

## 3. Motor B — NAS100 Opening Range V1.1 (`NasdaqORBEngine`)

1. **Opening Range (`09:30–09:45 NY`)**: validado en velas M1 completas (`integrity_ok = True`), bloqueado en feriados US o rangos incompletos.
2. **Rompimiento M5 y ventana operativa**: primera vela M5 cerrada entre `09:45` y `11:00 NY` cuyo cierre supere `ORH` (BUY) o perfore `ORL` (SELL). Si una M5 posterior cierra dentro del rango antes del gatillo, se invalida (`STRUCTURE_NOT_CONFIRMED`).
3. **Retesteo completo multi-vela y vida de niveles**:
   - Desde `breakout_bar.close_time` hasta `retest_deadline_utc` (máx. 15 min / 11:00 NY), registra todas las excursiones del retesteo (`retest_extreme`), verifica contacto dentro de `retest_tolerance_ticks` + vela M1 de continuación fuera del rango.
   - Actualiza causalmente niveles externos `NAS100` (`AVAILABLE -> TOUCHED -> SWEPT -> CONSUMED`); si el precio alcanza el objetivo externo antes del gatillo, invalida el setup (`INSUFFICIENT_TARGET_SPACE`).
4. **SL Estructural Conservador (`_compute_structural_sl`)**:
   - Selecciona el extremo más conservador entre `retest_extreme` y el último pivote M5 `2+2` confirmado sin lookahead dentro de la sesión (`>= or_start_utc` y `confirmed_at_utc <= trigger_close_utc`), aplica `sl_buffer_ticks` (+ spread en SELL) sin piso arbitrario de puntos y persiste el desglose en `sl_audit`.
