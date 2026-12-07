# Gestión de Riesgo y Ejecución — NanoLiquidity V1.2

## 1. Reglas Financieras Inmutables (`risk.py` & `config.py`)

| Regla | Valor / Restricción | Validación |
|---|---|---|
| Riesgo máximo por operación | `<= USD 25.00` (`max_risk_per_trade_usd`) | Pre-trade y post-fill; redondeo de lote `snap_volume_down` |
| Presupuesto de pérdida diario y exposición simultánea | Pérdida diaria `<= USD 100.00` (`daily_loss_budget_usd`, corte `00:00 ART`); exposición simultánea `<= USD 75.00` (`max_simultaneous_exposure_usd`, máx. 3 posiciones) | Reserva atómica por posición; las ganancias no amplían el presupuesto diario |
| Objetivo operativo diario | `USD 100.00` (`daily_target_usd`) | Informativo estadístico sin desactivar límites |
| Ratio Riesgo/Beneficio Neto | **`4.00R` fijo** (`min_net_rr = 4.0`, `fixed_target_rr = 4.0`) | Exige espacio libre `>= 4.0R` hasta liquidez principal más cercana (`DAILY`/`SESSION`/`M15_EQUAL_LEVELS`/`ORB_EXTREME`); fija TP en `4.0R` netos (`FIXED_4R`) |
| Referencias M15 intermedias | `collect_intermediate_m15_references` | Pivotes `M15_STRUCTURE` individuales se registran en `intermediate_structural_refs` sin bloquear por sí solos un objetivo `4R` válido |
| Costos en el cálculo de RR | Spread + slippage buffer + comisión + swap | `swap_mode == 1` convertido por `(point / trade_tick_size) * tick_value * swap_days` (`predictable_swap_days = 1`) |
| Gestión prohibida | Sin break-even, trailing ni cierres parciales | Bloqueado estructuralmente en `validate_config` |
| SL inamovible tras fill | Prohibido ampliar SL post-fill | Si post-fill `risk > USD 25` -> `CORRECTIVE_RISK_EXCEEDED`; si `RR < 4.0R` -> solo reajusta TP dentro de liquidez validada o cierra (`CORRECTIVE_RR_BREACH`) |

---

## 2. Catálogo Completo de `RejectionCode` V1.2 (`models.py`)

Todo rechazo estratégico, estructural, económico o de infraestructura registra un código estandarizado en `setups`, `setup_transitions`, `signals` o `execution_attempts`, incluyendo en V1.2 `TOUCH_ONLY`, `ALREADY_BEYOND`, `CROSS_NOT_CONFIRMED`, `GAP_JUMP_NOT_VALID_SWEEP`, `RECLAIM_TIMEOUT`, `REJECTION_WICK_TOO_SMALL`, `REJECTION_CLOSE_OUTSIDE_VALID_SIDE`, `REJECTION_REENTRY_BEFORE_EXIT`, `CONFIRMATION_NOT_VALID`, `CONFIRMATION_TIMEOUT`, `SETUP_EXTREME_INVALIDATED`, `SWEEP_EXTREME_INVALIDATED`, `LEVEL_EXPIRED`, `LEVEL_ALREADY_CONSUMED`, `DUPLICATE_SETUP`, `STRUCTURE_NOT_AVAILABLE`, `STRUCTURE_NOT_CONFIRMED`, `NO_VALID_TARGET`, `INSUFFICIENT_TARGET_SPACE`, `RR_BELOW_4`, `SPREAD_TOO_HIGH`, `RISK_BUDGET_EXHAUSTED`, `MINIMUM_VOLUME_EXCEEDS_RISK`, `MARGIN_INSUFFICIENT`, `H1_DIRECTION_REJECTED`, `NEWS_BLOCKED`, `MARKET_CLOSED`, `FEED_STALE`, `EXECUTION_ERROR` y `CORRECTIVE_RR_BREACH`.

---

## 3. Protecciones Operativas de Cuenta y Mercado

- **Cuenta DEMO exclusivamente**: `validate_account` rechaza cualquier cuenta cuyo `trade_mode != 0` (`NO_DEMO`), o cuentas en modo Netting (solo Hedge permitido).
- **Calendario Económico**: bloquea nuevas entradas `15 min` antes y después de eventos `USD High` (o ante caché vencida / cobertura semanal faltante).
- **Cierre semanal obligatorio (`resolve_effective_weekly_close`)**: bloquea entradas 30 min antes del cierre del símbolo y fuerza cierre de posiciones abiertas 15 min antes (respetando sesiones cortas/cierres anticipados reales).
- **Aislamiento de Magics**: únicamente gestiona órdenes/posiciones con Magic en `{26120101, 26120102, 26120103}` sin interferir con `NanoMachineGun` u otros bots.
