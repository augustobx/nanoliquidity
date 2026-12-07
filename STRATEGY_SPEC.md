# Especificación Estratégica — NanoLiquidity V1.2 (`engine_version = 1.2.0`)

Todas las reglas operan exclusivamente sobre **velas cerradas** confirmadas, **sin repintado** y con **un único motor estratégico compartido** entre `BACKTEST`, `MONITOR_ONLY` y `DEMO_ORDERS`. El modo `LIVE` permanece deshabilitado.

---

## 1. Modalidades y Presupuesto Compartido

| Modalidad | Símbolo | Magic Number | Motor | Filtro H1 |
|---|---|---|---|---|
| `GOLD_LIQUIDITY_TREND` (V1) | `XAUUSD` | `26120101` | Motor A (`LiquidityHunterEngine`) | Obligatorio (`ALCISTA`→BUY, `BAJISTA`→SELL) |
| `GOLD_LIQUIDITY_FREE` (V2) | `XAUUSD` | `26120102` | Motor A (`LiquidityHunterEngine`) | Omitido en ejecución (registrado en auditoría) |
| `NASDAQ_OPENING_RANGE` (V3) | `NAS100` | `26120103` | Motor B (`NasdaqORBEngine`) | Sin filtro H1; ventana `09:30–16:00 NY` |

- **Riesgo máximo por operación**: `USD 25.00`.
- **Presupuesto diario y exposición simultánea**: pérdida diaria máxima `USD 100.00` (`daily_loss_budget_usd`, corte `00:00 America/Argentina/Buenos_Aires`) y exposición simultánea máxima `USD 75.00` (`max_simultaneous_exposure_usd`, máx. 3 posiciones simultáneas), con prioridad alternada entre `V1` y `V2` en señales simultáneas de oro.
- **TP Operativo Fijo `4.0R` neto**: toda operación aprobada valida espacio libre neto `>= 4.00R` hasta el obstáculo principal más cercano (`DAILY`, `SESSION`, `M15_EQUAL_LEVELS`, `ORB_EXTREME`) y fija el Take Profit exactamente en **`4.00R` netos** (`tp_method = "FIXED_4R"`).

---

## 2. Mapa de Liquidez e Integridad Estructural (`liquidity.py`)

1. **Integridad estricta sin aproximaciones ficticias**:
   - `PDH`/`PDL`: requiere completitud `>= 80%` sobre `expected_operational_day_window_utc`; días incompletos se marcan `INCOMPLETE_DATA` sin inventar niveles diarios.
   - `ASIA`, `LONDRES` y `NUEVA_YORK`: requieren `>= 95%` de las velas esperadas en su ventana; sesiones incompletas o feriados se marcan `INCOMPLETE_DATA` / `HOLIDAY_NO_SESSION` sin publicar niveles utilizables.
2. **Estructura `M15` y Zonas `Equal Highs` / `Equal Lows`**:
   - Pivotes `M15` (`2+2`) causales tras `confirmed_at_utc`, con vigencia máxima de `24 horas` (`m15_level_ttl_hours = 24`) e invalidez irreversible al romper o expirar.
   - Zonas `M15_EQUAL_HIGHS` / `M15_EQUAL_LOWS` (`zone_low..zone_high`): `>= 2` pivotes del mismo lado separados `3..48` velas M15 dentro de tolerancia causal `max(2 ticks, 5% de la mediana de rango de las últimas 20 velas M15)`.
   - Consolidación jerárquica prioritaria (`DAILY > SESSION > M15_EQUAL_LEVELS > M15_STRUCTURE`) preservando todas las etiquetas fusionadas y envolvente de zona.

---

## 3. Motor A — XAUUSD V1.2 (`LiquidityHunterEngine`)

Unificación completa en temporalidad **`M1`** (eliminando el cuello de botella V1.1 de M5 reclaim + pivote M1 `2+2`), con dos familias explícitas mutuamente excluyentes por barra:

1. **Barrido de Liquidez (`LIQUIDITY_SWEEP`)**:
   - **Cruce causal M1 (`evaluate_causal_sweep`)**: exige cruce real sobre la frontera exterior de la zona/nivel respecto a la vela M1 previa (`NORMAL_CROSS` o `GAP_THROUGH`). `TOUCH_ONLY` y `ALREADY_BEYOND` nunca inician barridos; los saltos de hueco no verificables pueden rechazarse explícitamente.
   - **Recuperación M1 (`<= 3` velas M1, `reclaim_max_m1_bars = 3`)**: cierra nuevamente del lado válido actualizando dinámicamente `sweep_extreme`; si vence el plazo expira (`RECLAIM_TIMEOUT`).
   - **Confirmación M1 directa (`<= 3` velas M1, `confirmation_max_m1_bars = 3`)**: primera vela M1 cerrada con cuerpo direccional válido (`close > open` en BUY, `close < open` en SELL) que rompa al cierre el `high` (BUY) o `low` (SELL) de la vela de reclaim. Cualquier invalidación del extremo emite `SETUP_EXTREME_INVALIDATED`.
2. **Rechazo de Liquidez (`LIQUIDITY_REJECTION`)**:
   - Si en lugar de cruzar el nivel, una vela M1 **toca la tolerancia/zona**, **cierra del lado válido**, posee rango no nulo (`high > low`) y su mecha de rechazo representa **`>= 50%` del rango total de la vela** (`rejection_min_wick_ratio = 0.50`), entra directamente en `WAITING_CONFIRMATION`.
   - Requiere salida clara del precio (`last_left_zone_at_utc`) antes de aceptar un re-rechazo sobre el mismo nivel vigente, evitando duplicar barrido y rechazo en el mismo evento.
   - Se confirma dentro de `<= 3` velas M1 con cuerpo direccional rompiendo el extremo favorable de la vela de rechazo (`CONFIRMATION_TIMEOUT` si expira).
3. **Stop Loss y Sesiones**:
   - Todas las sesiones activas operables permitidas para XAUUSD; SL estructural detrás de `sweep_extreme` (+ buffer `1 tick`) y en `SELL` suma explícitamente `observed_spread_px` Ask (`ASK_SPREAD_PLUS_BUFFER`).

---

## 4. Motor B — NAS100 Opening Range V1.2 (`NasdaqORBEngine`)

1. **Opening Range (`09:30–09:45 NY`)**: validado en velas M1 completas (`integrity_ok = True`), bloqueado en feriados US o rangos incompletos.
2. **Ventana Operativa Extendida hasta `16:00 NY`**: `resolve_orb_effective_end_utc` extiende los rompimientos válidos hasta el cierre de NY (`16:00 NY`), ajustando automáticamente a cierres anticipados conocidos (ej. Black Friday `13:15 NY`) y feriados sin usar heurísticas arbitrarias.
3. **Control `rearm_ready` sin duplicados**: cierres M5 consecutivos por fuera del rango no generan rompimientos duplicados; cuando el precio cierra de regreso dentro del OR, invalida el falso breakout activo y re-arma el detector (`rearm_ready = True`) para permitir un nuevo rompimiento limpio posterior.
4. **Corrección Definitiva del SL Estructural (`_compute_structural_sl`)**:
   - Excluye obligatoriamente todo pivote M5 cuyo origen sea anterior al cierre de la barra de rompimiento (`origin_utc < breakout_bar.close_time` → `PRE_BREAKOUT_REJECTED`) o cuya confirmación ocurra después del gatillo (`FUTURE_UNCONFIRMED_REJECTED`).
   - El SL combina exclusivamente `retest_extreme` completo y pivotes M5 `2+2` confirmados post-breakout, eliminando distancias anómalas heredadas de V1.0/V1.1 (como los `82.3–469.9 pts` pre-apertura observados en auditoría).
