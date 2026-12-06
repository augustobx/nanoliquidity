# NanoLiquidity V1.1

Sistema autónomo de trading algorítmico basado en acción del precio, barridos causales de liquidez, recuperación M5, confirmación estructural M1 `2+2`, Opening Range de NASDAQ (`NAS100`) y Take Profit fijo neto `4.0R`, preparado para auditoría técnica y operación exclusiva en cuenta **DEMO** de Pepperstone vía MetaTrader 5.

**Directorio del proyecto**: `C:\NanoLabs\NanoLiquidity`  
**Versión actual**: `1.1.0` (`ENGINE_VERSION = "1.1.0"`, `config.json` en `operational_mode = "MONITOR_ONLY"`).

---

## Principios Fundamentales

- **Motor Único (`engine.py`)**: exactamente el mismo código estratégico y gestor de riesgo corre en `BACKTEST`, `MONITOR_ONLY` y `DEMO_ORDERS`, variando únicamente los adaptadores (`SimulatedClock`/`RealClock`, `VirtualBrokerGateway`/`RealMT5Gateway`, `ChronologicalEventPlanner` min-heap, `HistoryWarehouse`).
- **Reglas V1.1**:
  - **XAUUSD (`GOLD_LIQUIDITY_TREND` y `GOLD_LIQUIDITY_FREE`)**: barrido causal M5 (`NORMAL_CROSS` / `GAP_THROUGH`) -> recuperación M5 (`<= 3` velas) -> ruptura confirmada en M1 de pivote estructural `2+2` (no retroactivo) dentro de `15` min -> spread Ask sumado al SL en `SELL`.
  - **NAS100 (`NASDAQ_OPENING_RANGE`)**: rango `09:30–09:45 NY`, rompimiento M5 y retesteo M1 multi-vela hasta `11:00 NY`, SL estructural conservador comparando extremo de retesteo vs pivote M5 `2+2` confirmado en sesión y ciclo de vida causal de niveles.
  - **TP Operativo Fijo `4.0R` neto**: valida liquidez `AVAILABLE` más cercana `>= 4.00R` (incluyendo spread, buffer de deslizamiento, comisión y swap previsible con `predictable_swap_days = 1`), fija el TP exactamente en `4.0R` (`FIXED_4R`) y prohíbe ampliar el SL tras el fill.
- **Trazabilidad Completa**: causalidad milisegundo (`signal/request/arrival/fill/active/close_time_msc`), cola cronológica de órdenes pendientes (`10008`), tabla de excursiones `0.5R..4.0R` verificada con NumPy sobre ticks Bid/Ask, 21 `RejectionCode`, embudo dual (setups vs eventos), replay visual y paquete `visual-audit.zip`.

---

## Documentación del Sistema

- [STRATEGY_SPEC.md](file:///C:/NanoLabs/NanoLiquidity/STRATEGY_SPEC.md) — Especificación estratégica V1.1 (Motor A XAUUSD y Motor B NAS100 ORB)
- [ARCHITECTURE.md](file:///C:/NanoLabs/NanoLiquidity/ARCHITECTURE.md) — Arquitectura de motor único, causalidad ms, planificador min-heap y módulos
- [RISK_MANAGEMENT.md](file:///C:/NanoLabs/NanoLiquidity/RISK_MANAGEMENT.md) — Gestión de riesgo USD 25/75, TP fijo 4R neto, post-fill y guardias de cuenta
- [CONFIGURATION.md](file:///C:/NanoLabs/NanoLiquidity/CONFIGURATION.md) — Parámetros `config.json` V1.1, validación atómica y seguridad Auth/CSRF
- [TEST_REPORT.md](file:///C:/NanoLabs/NanoLiquidity/TEST_REPORT.md) — Suite automatizada (27 pruebas) y verificación HTTP/DOM/JS
- [AUDIT_REPORT.md](file:///C:/NanoLabs/NanoLiquidity/AUDIT_REPORT.md) — Matriz de auditoría V1.1 y preservación de corridas históricas V1.0
- [KNOWN_LIMITATIONS.md](file:///C:/NanoLabs/NanoLiquidity/KNOWN_LIMITATIONS.md) — Restricciones y limitaciones transparentes
- [CHANGELOG.md](file:///C:/NanoLabs/NanoLiquidity/CHANGELOG.md) — Registro completo de cambios `1.0.0` -> `1.1.0`

---

## Verificación Rápida

```powershell
cd C:\NanoLabs\NanoLiquidity
python -m pytest -v
```
