# NanoLiquidity V1.0

Sistema autónomo de trading algorítmico determinista basado en acción del precio, estructura de mercado, barridos de liquidez y rompimientos confirmados, desarrollado de forma independiente para MetaTrader 5 (Pepperstone DEMO).

## Características Principales

- **Tres modalidades independientes con Magic Numbers exclusivos**:
  - `GOLD_LIQUIDITY_TREND` (`V1`, XAUUSD, Magic `26120101`): barrido de liquidez + recuperación + MSS + retroceso M1, filtrado estrictamente por estructura direccional H1 (`ALCISTA` para BUY, `BAJISTA` para SELL).
  - `GOLD_LIQUIDITY_FREE` (`V2`, XAUUSD, Magic `26120102`): comparte exactamente el mismo motor de detección de eventos y setups que V1, sin rechazo por sesgo H1.
  - `NASDAQ_OPENING_RANGE` (`V3`, NAS100, Magic `26120103`): Opening Range Breakout (`09:30–09:45 America/New_York`) con retesteo obligatorio hasta las `11:00 NY`.
- **Regla fundamental de 4R netos**: siempre identifica primero la liquidez objetivo real más cercana y valida posteriormente `RR neto >= 4.0` tras spread, comisiones ida y vuelta, reserva de slippage y swap previsible.
- **Gestión de riesgo estricta**: máximo USD 25 por operación, presupuesto diario global USD 100 (corte 00:00 `America/Argentina/Buenos_Aires`), máximo 3 posiciones simultáneas (1 por modalidad, exposición máx. USD 75), reserva atómica en SQLite WAL, sin martingala, sin break-even automático, sin trailing stop ni cierres parciales.
- **Seguridad operativa**: modo predeterminado `MONITOR_ONLY` (observación sin envío de órdenes). Solo habilita órdenes DEMO tras autorización explícita (`--enable-demo-orders`), únicamente en cuentas DEMO Pepperstone USD en modo Hedge.
- **Backtesting con Motor Único (`BACKTEST`)**: ejecuta exactamente el mismo `NanoLiquidityEngine` sobre `VirtualClock`, `VirtualBrokerGateway` tick-a-tick y almacén Parquet (`data/history/`), con descargador automático incremental desde MT5, calendario histórico USD, checkpoints pausa/reanudación, auditoría determinista de paridad Demo vs Backtest y sección integrada en el dashboard.
- **Dashboard profesional independiente**: FastAPI + WebSocket + Lightweight Charts + diseño oficial NanoLabs (Login espacial Canvas 2D y Theme 2 en tema claro con letras negras y selector de 7 paletas) en `http://127.0.0.1:8771`.

## Instalación rápida (Windows PowerShell)

```powershell
cd C:\NanoLabs\NanoLiquidity
.\instalar.ps1
```

## Ejecución

- Modo seguro por defecto (`MONITOR_ONLY`, sin envío de órdenes):
  ```powershell
  .\iniciar.ps1
  ```
- Solo dashboard (independiente del motor):
  ```powershell
  .\iniciar.ps1 -DashboardOnly
  ```
- Solo motor con autorización explícita de órdenes DEMO (tras auditoría):
  ```powershell
  .\iniciar.ps1 -EngineOnly -EnableDemoOrders
  ```
- Detener procesos:
  ```powershell
  .\detener.ps1
  ```
- Diagnóstico integral:
  ```powershell
  .\diagnostico.ps1
  ```

## Documentación incluida

- [ARCHITECTURE.md](ARCHITECTURE.md): Arquitectura modular, concurrencia, zonas horarias y verificación empírica de timestamps MT5.
- [STRATEGY_SPEC.md](STRATEGY_SPEC.md): Reglas exactas de Motor A (XAUUSD) y Motor B (NAS100) y máquina de estados.
- [RISK_MANAGEMENT.md](RISK_MANAGEMENT.md): Fórmulas de lotaje, RR neto, presupuesto diario, cierre semanal y métricas matemáticas.
- [CONFIGURATION.md](CONFIGURATION.md): Parámetros configurables, seguridad, adaptador MQL5 y autenticación local.
- [TEST_REPORT.md](TEST_REPORT.md): Resultados detallados de la suite `pytest`.
- [AUDIT_REPORT.md](AUDIT_REPORT.md): Matriz de correspondencia requisito–código y verificación MT5 real de solo lectura.
- [KNOWN_LIMITATIONS.md](KNOWN_LIMITATIONS.md): Limitaciones documentadas sin ocultar bloqueos.
- [CHANGELOG.md](CHANGELOG.md): Registro de la versión V1.0.0.
