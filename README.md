# NanoLiquidity V1.2

Sistema autónomo de trading algorítmico basado en acción del precio, liquidez relevante (`PDH`/`PDL`, sesiones completas, Swings `M15` con TTL 24h y zonas `Equal Highs`/`Equal Lows`), detección directa `M1` de barridos y rechazos, Opening Range de NASDAQ (`NAS100`) extendido hasta cierre de NY con protección post-breakout del SL, y Take Profit fijo neto `4.0R`, preparado para auditoría técnica y operación exclusiva en cuenta **DEMO** de Pepperstone vía MetaTrader 5.

**Directorio del proyecto**: `C:\NanoLabs\NanoLiquidity`  
**Versión actual**: `1.2.0` (`ENGINE_VERSION = "1.2.0"`, `config.json` en `operational_mode = "MONITOR_ONLY"`).

---

## Principios Fundamentales

- **Motor Único (`engine.py`)**: exactamente el mismo núcleo estratégico, evaluación de liquidez, gestor de riesgo y máquinas de estados corre en `BACKTEST`, `MONITOR_ONLY` y `DEMO_ORDERS`, variando exclusivamente los adaptadores (`VirtualClock`/`RealClock`, `VirtualBrokerGateway`/`RealMT5Gateway`, `ChronologicalEventPlanner` min-heap, `RuntimeEventAdapter`, `HistoryWarehouse`).
- **Reglas V1.2**:
  - **Integridad de sesiones y liquidez (`liquidity.py`)**: `PDH`/`PDL` exigen cobertura diaria `>= 80%`, `ASIA`/`LONDRES`/`NUEVA_YORK` exigen `>= 95%`; incorporación de swings `M15` (`2+2`, TTL `24h`) y zonas `Equal Highs`/`Equal Lows` (`3..48` barras M15, tolerancia causal `max(2 ticks, 5% mediana rango 20 velas)`), con consolidación priorizada (`DAILY > SESSION > M15_EQUAL_LEVELS > M15_STRUCTURE`).
  - **Motor A — XAUUSD (`GOLD_LIQUIDITY_TREND` y `GOLD_LIQUIDITY_FREE`)**: detección unificada directa en `M1` con dos familias mutuamente excluyentes por evento — **Barrido (`LIQUIDITY_SWEEP`)** (cruce causal -> reclaim M1 `<= 3` velas -> ruptura M1 direccional `<= 3` velas) y **Rechazo (`LIQUIDITY_REJECTION`)** (toque de zona + cierre lado válido + mecha `>= 50%`, protección división por cero -> ruptura M1 direccional `<= 3` velas) — más spread Ask en `SELL` y todas las sesiones habilitadas.
  - **Motor B — NAS100 (`NASDAQ_OPENING_RANGE`)**: rango `09:30–09:45 NY`, ventana operativa extendida hasta **`16:00 NY`** (con ajuste automático a cierres anticipados y feriados vía `resolve_orb_effective_end_utc`), control `rearm_ready` sin duplicados tras cierres consecutivos fuera del rango, exclusión estricta de pivotes **pre-breakout** en el SL estructural y aceptación exclusiva de pivotes M5 confirmados post-breakout.
  - **Broker Virtual y Auditoría de Integridad (`virtual_broker.py`, `history_downloader.py`)**: secuencia causal por tick mismo-ms (`fill_tick_seq` + `last_tick_idx`), clasificación explícita de discontinuidades (`UNVERIFIABLE_CLOSURE` en lugar de suponer feriados), auditoría NumPy vectorizada de ticks (`38,298,478` XAUUSD / `20,854,464` NAS100) y reconstrucción gráfica de setups rechazados en dashboard y `visual-audit.zip`.

---

## Documentación del Sistema

- [STRATEGY_SPEC.md](file:///C:/NanoLabs/NanoLiquidity/STRATEGY_SPEC.md) — Especificación estratégica V1.2 (Motor A XAUUSD y Motor B NAS100 ORB)
- [ARCHITECTURE.md](file:///C:/NanoLabs/NanoLiquidity/ARCHITECTURE.md) — Arquitectura de motor único, causalidad ms, adaptador de eventos e integridad histórica
- [RISK_MANAGEMENT.md](file:///C:/NanoLabs/NanoLiquidity/RISK_MANAGEMENT.md) — Gestión de riesgo USD 25/75/100, TP fijo 4R neto, referencias M15 y catálogo `RejectionCode`
- [CONFIGURATION.md](file:///C:/NanoLabs/NanoLiquidity/CONFIGURATION.md) — Parámetros `config.json` V1.2, validación atómica y seguridad Auth/CSRF
- [TEST_REPORT.md](file:///C:/NanoLabs/NanoLiquidity/TEST_REPORT.md) — Suite automatizada (33/33 pruebas `pytest`) y verificación real en Chromium headless CDP
- [AUDIT_REPORT.md](file:///C:/NanoLabs/NanoLiquidity/AUDIT_REPORT.md) — Matriz de auditoría V1.2 y preservación intacta de corridas V1.0 y V1.1
- [KNOWN_LIMITATIONS.md](file:///C:/NanoLabs/NanoLiquidity/KNOWN_LIMITATIONS.md) — Restricciones, cobertura histórica verificada y limitaciones transparentes
- [CHANGELOG.md](file:///C:/NanoLabs/NanoLiquidity/CHANGELOG.md) — Registro completo de cambios `1.0.0` -> `1.1.0` -> `1.2.0`

---

## Verificación Rápida

```powershell
cd C:\NanoLabs\NanoLiquidity
python -m pytest -v
```
