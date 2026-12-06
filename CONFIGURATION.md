# Guía de Configuración y Seguridad — NanoLiquidity V1.1

## 1. Archivo `config.json` (`version = "1.1.0"`) y `config.example.json`

`config.json` mantiene `"operational_mode": "MONITOR_ONLY"` por defecto y **nunca** almacena contraseñas, tokens ni credenciales MT5.

### Parámetros Clave en V1.1
- `version`: `"1.1.0"`.
- `operational_mode`: `"MONITOR_ONLY"` (predeterminado), `"PAUSED"` o `"DEMO_ORDERS"` (el modo `"LIVE"` está prohibido).
- `dashboard.host` / `dashboard.port`: `"127.0.0.1"` / `8771` (solo loopback local).
- `modalities`:
  - `GOLD_LIQUIDITY_TREND`: `enabled: true`, `magic: 26120101`, `symbol: "XAUUSD"`, `max_positions: 1`
  - `GOLD_LIQUIDITY_FREE`: `enabled: true`, `magic: 26120102`, `symbol: "XAUUSD"`, `max_positions: 1`
  - `NASDAQ_OPENING_RANGE`: `enabled: true`, `magic: 26120103`, `symbol: "NAS100"`, `max_positions: 1`
- `risk`: `max_risk_per_trade_usd: 25.0`, `daily_loss_budget_usd: 100.0`, `max_simultaneous_exposure_usd: 75.0`, `max_positions_total: 3`, `max_positions_per_modality: 1`, `min_net_rr: 4.0`, `fixed_target_rr: 4.0` (debe ser `>= min_net_rr`), `daily_target_usd: 100.0`, `min_equity_usd: 5000.0`.
- `strategy_liquidity`:
  - `reclaim_max_m5_bars: 3`, `confirmation_window_minutes: 15`, `m1_pivot_left: 2`, `m1_pivot_right: 2`, `h1_pivot_left: 2`, `h1_pivot_right: 2`, `m5_pivot_left: 2`, `m5_pivot_right: 2`, `level_consolidate_ticks: 1`.
- `strategy_orb`:
  - `or_start_ny: "09:30"`, `or_end_ny: "09:45"`, `entry_end_ny: "11:00"`, `retest_window_minutes: 15`, `m5_pivot_left: 2`, `m5_pivot_right: 2`.
- `execution`:
  - `commission_round_trip_per_lot`: `{"XAUUSD": 7.34, "NAS100": 0.0}`
  - `slippage_buffer_ticks`: `{"XAUUSD": 3, "NAS100": 3}`
  - `max_spread_ticks`: `{"XAUUSD": 80, "NAS100": 60}`, `max_spread_fraction_of_sl: 0.15`
  - `retest_tolerance_ticks: 1`, `sl_buffer_ticks: 1`, `tp_margin_ticks: 1`
  - **`predictable_swap_days: 1`** (actualizado desde `0` en V1.0 para incluir 1 día de rollover swap previsible dentro del RR neto mínimo de 4.0R).
- `news.block_before_minutes` / `news.block_after_minutes`: `15` / `15`.
- `weekly_close.block_entries_before_minutes` / `force_close_before_minutes`: `30` / `15`.

---

## 2. Validación Atómica desde Dashboard

Cualquier cambio enviado a `POST /api/config` pasa por `apply_config_patch` y `validate_config` (prohíbe `min_net_rr < 4.0`, `fixed_target_rr < min_net_rr`, `predictable_swap_days < 0`, alterar Magics, habilitar cuentas reales o activar break-even/trailing/parciales), persiste atómicamente vía archivo temporal + `os.replace` y registra `before_json`/`after_json` en `config_versions`.

---

## 3. Seguridad y Autenticación Local

- Usuarios almacenados en `auth_users` con `PBKDF2-HMAC-SHA256` (200.000 iteraciones, salt aleatorio 16 bytes) y cookie `HttpOnly` (`SameSite=Strict`) + `X-NL-CSRF`.
- Las exportaciones ZIP de diagnóstico vivo y `visual-audit.zip` excluyen estrictamente contraseñas, tokens, cookies y tablas `auth_users` / `auth_sessions`.
