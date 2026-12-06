# Gestión de Riesgo, RR Neto y Contabilidad — NanoLiquidity V1.0

## 1. Parámetros Base de Riesgo (`config.json`)

| Parámetro | Valor Inicial | Regla |
|---|---:|---|
| Capital de referencia | USD 10.000 | Solo referencia estadística |
| Riesgo máximo por posición | USD 25 | Redondeo de volumen siempre hacia abajo |
| Presupuesto diario global | USD 100 | Jornada contable 00:00 `America/Argentina/Buenos_Aires` |
| Exposición simultánea máxima | USD 75 | Máximo 3 posiciones abiertas de USD 25 |
| Posiciones por modalidad | 1 | Máximo 1 por cada modalidad (V1, V2, V3) |
| RR neto mínimo | 4.0R | Validado pre-envío y revalidado post-fill |
| Break-even / Trailing / Parciales | Desactivados | Prohibidos por especificación |

## 2. Regla Fundamental de RR Neto >= 4R (`nanoliquidity/risk.py`)

1. Se identifica el nivel de liquidez disponible **más cercano** en la dirección de la operación (`select_nearest_liquidity_target`). Está prohibido ignorar un nivel intermedio para inflar el RR.
2. El TP se ubica con margen técnico (`tp_margin_ticks * tick_size`) antes del nivel objetivo, normalizado al `trade_tick_size`.
3. Se utiliza `Ask` (BUY) o `Bid` (SELL) como entrada estimada (el spread queda incluido una sola vez entre el precio de entrada y el precio ejecutable de salida).
4. Se construye el peor escenario de entrada con reserva de deslizamiento (`worst_entry = entry +/- slippage_buffer_ticks * tick_size`).
5. Se consulta al broker (`order_calc_profit`) por el riesgo y beneficio unitario de 1.0 lote, sumando:
   - Comisión ida y vuelta por lote (`commission_round_trip_per_lot`).
   - Swap previsible si `predictable_swap_days > 0` (marcado explícitamente como estimación cuando aplica).
6. Cálculo de volumen:
   $$\text{volume} = \left\lfloor \frac{\min(\text{max\_risk\_per\_trade}, \text{disponible})}{\text{unit\_worst\_loss} + \text{comisión} + \text{swap\_est}} \right\rfloor_{\text{step}}$$
   Si $\text{volume} < \text{volume\_min}$, se descarta la operación (`MIN_LOT_EXCEEDS_RISK`).
7. Validación RR neto:
   $$\text{RR}_{\text{neto}} = \frac{\text{worst\_gain} - \text{comisión} - \text{swap\_est}}{\text{worst\_loss} + \text{comisión} + \text{swap\_est}} \ge 4.0$$
8. Post-fill (`_verify_and_remediate_post_fill`): se recalcula riesgo y RR neto con el `price_open` y `volume` reales del fill. Si supera el riesgo máximo o cae por debajo de `4.0R`, se ejecuta un **cierre correctivo** inmediato sin ampliar SL ni inventar otro TP.

## 3. Presupuesto Diario y Exposición Correlacionada

Para el día contable Argentina $[T_{\text{inicio}}, T_{\text{fin}})$:

- `realized_losses_today` = $\sum \max(0, -\text{net\_pnl})$ sobre posiciones cerradas hoy. **Las ganancias no compensan ni restauran pérdidas previas del día.**
- `open_reserved_risk` = $\sum \text{risk\_usd}$ de todas las posiciones actualmente abiertas (incluidas las mantenidas entre jornadas).
- `pending_reserved_risk` = $\sum \text{amount\_usd}$ de reservas en estado `PENDING` (órdenes en tránsito).
- `budget_remaining` = $\max(0, \text{daily\_loss\_budget} - (\text{realized\_losses\_today} + \text{open\_reserved\_risk} + \text{pending\_reserved\_risk}))$.

La comprobación y reserva se ejecutan dentro de una transacción SQLite `BEGIN IMMEDIATE` (`try_reserve_atomic`), garantizando atomicidad ante señales simultáneas. Cuando V1 y V2 compiten por el último cupo disponible, se aplica una política determinista de prioridad alternada (`order_gold_modalities_by_priority`).

## 4. Cierre Semanal Obligatorio (`resolve_effective_weekly_close`)

- Cada instrumento (`XAUUSD`, `NAS100`) se evalúa de manera independiente.
- Fuentes consultadas en orden de prioridad:
  1. `weekly_close.early_closes` en `config.json`.
  2. Archivo exportado por MQL5 (`nanoliquidity_sessions.json` vía `SymbolInfoSessionTrade`).
  3. Calendario conocido de cierres anticipados US (ej. Black Friday: `NAS100` `13:15 NY`, `XAUUSD` `14:45 NY`).
  4. Horario de cierre regular de viernes en Pepperstone (`16:55 America/New_York`, verificado empíricamente en barras M1 históricas de nov–dic 2026).
- Bloqueo de nuevas entradas: `30` minutos antes del cierre efectivo (configurable) o ante `trade_mode == 3` (`CLOSEONLY`).
- Cierre obligatorio: `15` minutos antes del cierre efectivo, solo sobre posiciones de NanoLiquidity (`magic` en `{26120101, 26120102, 26120103}`).

## 5. Definición Matemática de Métricas Históricas (`accounting.py`)

- **Neto por posiciones completas**: $\sum \text{net\_pnl}$ de posiciones cerradas dentro del período, donde $\text{net\_pnl} = \text{gross\_pnl} + \text{commission} + \text{swap} + \text{fee}$.
- **Flujo de caja del período (`net_cashflow_period_usd`)**: $\sum \text{net\_pnl}$ de deals individuales cuyo timestamp cae dentro del período (distingue movimientos parciales o comisiones de apertura de posiciones abiertas antes de medianoche).
- **Win Rate (%)**: $100 \times \frac{\text{ganadoras}}{\text{cerradas}}$ (si `cerradas == 0`, devuelve `None`).
- **Profit Factor**: $\frac{\sum \text{ganancias}}{\left|\sum \text{pérdidas}\right|}$ (si `pérdidas == 0` o `cerradas == 0`, devuelve `None`; nunca fabrica ratios ficticios).
- **Expectativa**: $\frac{\text{neto posiciones}}{\text{cerradas}}$.
- **R acumuladas**: $\sum_{i} \frac{\text{net\_pnl}_i}{\text{risk\_usd}_i}$.
- **RR efectivo**: promedio de $\frac{\text{net\_pnl}_i}{\text{risk\_usd}_i}$ sobre operaciones cerradas.
- **Drawdown máximo**: $\max_t (\text{pico acumulado}_t - \text{curva}_t)$ sobre la serie cronológica de cierres.
- **MFE / MAE**: máxima excursión favorable y adversa registrada en ticks/cotizaciones en vivo, junto con su conteo de muestras y etiqueta de calidad (`COMPLETA`, `PARCIAL`, `SIN_MUESTRAS`).
