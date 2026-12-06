# Especificación de Estrategias — NanoLiquidity V1.0

Este documento describe exactamente las reglas implementadas en el código fuente, sin indicadores adicionales ni inteligencia artificial.

## 1. Motor A: XAUUSD Liquidity Hunter (`nanoliquidity/strategy_liquidity.py`)

Consumido simultáneamente por **V1 (`GOLD_LIQUIDITY_TREND`)** y **V2 (`GOLD_LIQUIDITY_FREE`)** desde un único núcleo de detección para impedir divergencias de sincronización.

### 1.1. Niveles de Liquidez (`nanoliquidity/liquidity.py`)
- **PDH / PDL**: máximo y mínimo de la última jornada operativa completa previa (rollover `17:00 America/New_York`) con al menos 12 velas M5 verificadas. Soporta fines de semana, feriados y sesiones parciales.
- **Sesiones estratégicas** (disponibles solo tras finalizar su ventana):
  - **Asia**: `09:00–15:00` `Asia/Tokyo` (`ASIA_HIGH`, `ASIA_LOW`).
  - **Londres**: `08:00–11:00` `Europe/London` (`LONDON_HIGH`, `LONDON_LOW`).
  - **Nueva York**: `08:30–11:30` `America/New_York` (`NY_HIGH`, `NY_LOW`).
- Mientras una sesión está abierta (`start_utc <= now_utc < end_utc`), se expone como `FORMING` (provisional en gráfico, no operable).
- Si dos niveles del mismo lado coinciden dentro de `1 * trade_tick_size` (`0.01` en XAUUSD), se consolidan preservando sus etiquetas originales en `merged_labels`.
- Un nivel barrido se marca como `SWEPT` y luego consumido (`consumed_level_ids`) para impedir múltiples entradas repetidas del mismo motor sobre el mismo nivel.

### 1.2. Estructura H1 y Pivotes 2+2
- Pivote Swing High: vela cerrada `i` cuyo `high` es estrictamente mayor que el de las 2 velas cerradas previas y las 2 velas cerradas posteriores.
- Pivote Swing Low: vela cerrada `i` cuyo `low` es estrictamente menor que las 2 velas cerradas previas y 2 posteriores.
- Confirmación estricta al cierre de la vela `i + 2` (`confirmed_at_utc = bars[i+2].close_time`). Nunca se usa retroactivamente.
- Clasificación sobre los 2 últimos Swing Highs y 2 últimos Swing Lows confirmados:
  - `ALCISTA`: `SH2 > SH1` y `SL2 > SL1`.
  - `BAJISTA`: `SH2 < SH1` y `SL2 < SL1`.
  - `LATERAL`: estructura mixta.
  - `INDETERMINADA`: menos de 2 SH o menos de 2 SL confirmados.
- **Diferencia exclusiva V1 vs V2 (`check_h1_filter`)**: V1 exige `ALCISTA` para `BUY` y `BAJISTA` para `SELL` (verificado tanto al confirmar el setup como antes de enviar la orden). V2 registra la estructura H1 pero nunca rechaza por ella.

### 1.3. Secuencia Obligatoria (BUY y SELL simétrico)
1. **Nivel disponible**: nivel inferior (`LOW`) disponible para `BUY` o superior (`HIGH`) para `SELL`.
2. **Barrido M5**: vela M5 cerrada penetra el nivel al menos `1 * tick_size` (`bar.low <= level - tick` para BUY; `bar.high >= level + tick` para SELL). Un simple toque no califica.
3. **Recuperación M5**: cierre M5 por encima del nivel (`BUY`) o por debajo (`SELL`) en la vela del barrido o dentro de las siguientes **3 velas M5**. Mientras no se recupera, se actualiza `sweep_extreme`. Si expira la ventana, pasa a `SETUP_EXPIRED`.
4. **Market Structure Shift (MSS)**: existe un pivote M5 relevante (`HIGH` para BUY, `LOW` para SELL) ya confirmado **estrictamente antes** de la vela del barrido. Una vela M5 cerrada **estrictamente posterior** a la recuperación (dentro de las siguientes **6 velas M5**) debe cerrar más allá de dicho pivote (`close > mss_level` para BUY; `close < mss_level` para SELL). Mecha sin cierre no califica.
5. **Retroceso y Gatillo M1**: dentro de los **15 minutos** posteriores a la confirmación del MSS, una vela M1 cerrada debe:
   - Tocar/atravesar `mss_level` (tolerancia inicial configurable `1 * tick_size`).
   - Cerrar nuevamente más allá de `mss_level`.
   - Tener cuerpo direccional (`close > open` para BUY; `close < open` para SELL).
   - No romper `sweep_extreme`.
6. **SL estructural**: `sweep_extreme - sl_buffer_ticks * tick_size` (BUY) o `+` (SELL), normalizado a `tick_size`.

---

## 2. Motor B: NAS100 Opening Range Breakout (`nanoliquidity/strategy_orb.py`)

Operado por **V3 (`NASDAQ_OPENING_RANGE`)** sobre `NAS100`.

1. **Formación del rango**: velas M1 cerradas desde las `09:30` inclusive hasta las `09:45` exclusive `America/New_York` (15 velas M1).
2. **Integridad obligatoria**: si falta al menos una vela M1 (`bar_count < 15`) o la jornada es feriado estadounidense (`us_observed_holiday` / evento `Holiday` USD), el estado pasa a `INCOMPLETE_DATA` o `INVALID_HOLIDAY` y no opera.
3. **Ventana operativa**: desde `09:45` hasta `11:00 America/New_York`. No abre nuevas posiciones tras las `11:00 NY`.
4. **Rompimiento M5**: vela M5 cerrada estrictamente por encima de `OR_HIGH` (BUY) o por debajo de `OR_LOW` (SELL), viniendo desde dentro o borde del rango.
5. **Retesteo obligatorio (15 min)**: dentro de los siguientes 15 minutos (y antes de las `11:00 NY`), una vela M1 cerrada debe tocar `OR_HIGH`/`OR_LOW` (tolerancia `1 * tick_size`), cerrar más allá del borde con cuerpo direccional.
6. **Invalidaciones**: cierre M5 de regreso dentro del rango, llegada al objetivo de liquidez antes de entrar, vencimiento de 15 minutos, fin de ventana 11:00 NY, o datos incompletos.
7. **SL estructural**: detrás del extremo real formado durante la fase de retesteo (`retest_extreme +/- sl_buffer_ticks * tick_size`).
8. **Objetivos de liquidez para NAS100**: `PDH/PDL`, `PREV_RTH_HIGH/LOW` (`09:30–16:00 NY` previo), `OVERNIGHT_HIGH/LOW` (entre cierre RTH previo y `09:30 NY` actual sobre cotizaciones válidas) y niveles de sesión disponibles.

---

## 3. Máquina de Estados Persistente

Estados implementados en `SetupState` (`models.py`) y registrados en `setup_transitions`:
`INITIALIZING`, `DATA_UNAVAILABLE`, `MARKET_CLOSED`, `SCANNING`, `WAITING_LIQUIDITY_SWEEP`, `SWEEP_DETECTED`, `WAITING_RECLAIM`, `RECLAIM_CONFIRMED`, `WAITING_MSS`, `MSS_CONFIRMED`, `WAITING_RETEST`, `RETEST_DETECTED`, `WAITING_TRIGGER`, `VALIDATING_TRADE`, `READY_TO_EXECUTE`, `ORDER_SUBMITTED`, `POSITION_OPEN`, `POSITION_CLOSED`, `SETUP_INVALIDATED`, `SETUP_EXPIRED`, `NEWS_BLOCKED`, `RISK_BLOCKED`, `EXECUTION_ERROR`, `PAUSED`.

Al reiniciar el motor, los setups activos previos que no llegaron a ejecutarse se marcan como `SETUP_EXPIRED` para evitar ejecuciones retroactivas sobre señales vencidas.
