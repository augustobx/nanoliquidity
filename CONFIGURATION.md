# Guía de Configuración y Seguridad — NanoLiquidity V1.0

## 1. Archivo `config.json` y `config.example.json`

`config.json` contiene los parámetros operativos iniciales (en modo `MONITOR_ONLY` por defecto). Nunca almacena contraseñas, tokens ni credenciales de MT5.

### Parámetros Clave
- `operational_mode`: `"MONITOR_ONLY"` (predeterminado), `"PAUSED"` o `"DEMO_ORDERS"`.
- `dashboard.host` / `dashboard.port`: `"127.0.0.1"` / `8771` (solo escucha en localhost).
- `modalities`:
  - `GOLD_LIQUIDITY_TREND`: `enabled: true`, `magic: 26120101`, `symbol: "XAUUSD"`, `max_positions: 1`
  - `GOLD_LIQUIDITY_FREE`: `enabled: true`, `magic: 26120102`, `symbol: "XAUUSD"`, `max_positions: 1`
  - `NASDAQ_OPENING_RANGE`: `enabled: true`, `magic: 26120103`, `symbol: "NAS100"`, `max_positions: 1`
- `execution.commission_round_trip_per_lot`: `{"XAUUSD": 7.34, "NAS100": 0.0}` (configurable en USD ida y vuelta por lote según tipo de cuenta Pepperstone).
- `execution.slippage_buffer_ticks`: `{"XAUUSD": 3, "NAS100": 3}`.
- `execution.max_spread_ticks`: `{"XAUUSD": 80, "NAS100": 60}`.
- `execution.max_spread_fraction_of_sl`: `0.15`.
- `execution.retest_tolerance_ticks`: `1`.
- `execution.sl_buffer_ticks`: `1`.
- `execution.tp_margin_ticks`: `1`.
- `execution.predictable_swap_days`: `0` (configurable si se desea descontar swap previsible de N días en el RR neto).
- `news.block_before_minutes` / `news.block_after_minutes`: `15` / `15` (mínimo obligatorio 15 min).
- `news.primary_url`: `"https://nfs.faireconomy.media/ff_calendar_thisweek.json"` (gratuita, sin API key).
- `news.secondary_url`: `"https://nfs.faireconomy.media/ff_calendar_nextweek.json"`.
- `weekly_close.block_entries_before_minutes` / `force_close_before_minutes`: `30` / `15`.

## 2. Validación Atómica desde Dashboard

Toda modificación enviada a `POST /api/config` pasa por `apply_config_patch` y `validate_config` (bloqueando RR < 4.0, Magic Numbers alterados, cuentas reales o activación de break-even/trailing/parciales), se guarda atómicamente vía archivo temporal + `os.replace`, y queda auditada en la tabla `config_versions` con `before_json`, `after_json`, actor y timestamp UTC.

## 3. Calendario Económico y Adaptador MQL5 Opcional

- Por defecto el sistema consume el feed gratuito oficial de ForexFactory/Faireconomy (`https://nfs.faireconomy.media/ff_calendar_thisweek.json`), sin costo ni credenciales.
- Si se desea usar el calendario nativo del terminal MetaTrader 5 y las sesiones exactas `SymbolInfoSessionTrade` del broker:
  1. Copiar `mql5/NanoLiquidityCalendarExporter.mq5` a `<DataFolder>\MQL5\Experts\` o `\MQL5\Services\`.
  2. Compilar en MetaEditor y adjuntar a cualquier gráfico del terminal.
  3. Exportará automáticamente `MQL5\Files\nanoliquidity_calendar.json` y `nanoliquidity_sessions.json`, los cuales `calendar_service.py` y `execution.py` detectan automáticamente.
- **Política de cobertura**: Si la caché supera `max_cache_age_minutes` (180 min) o la ventana semanal del proveedor no cubre el instante actual, el estado pasa a `STALE` / `COVERAGE_MISSING` y bloquea nuevas entradas.

## 4. Seguridad y Autenticación Local del Dashboard

- Las contraseñas locales se almacenan en `auth_users` mediante `PBKDF2-HMAC-SHA256` (200.000 iteraciones, salt aleatorio de 16 bytes).
- Las sesiones utilizan cookie `HttpOnly` (`SameSite=Strict`) + cabecera `X-NL-CSRF` validada por `hmac.compare_digest`.
- Para crear o restablecer la contraseña desde consola:
  ```powershell
  python -m nanoliquidity.auth_cli set-user --username operador --password "TuClaveSegura123"
  ```
- Las exportaciones ZIP de diagnóstico excluyen estrictamente las tablas `auth_users` y `auth_sessions`.
