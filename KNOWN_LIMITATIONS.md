# Limitaciones Conocidas — NanoLiquidity V1.0

1. **Verificación visual en navegador real**:
   - Resuelto mediante ejecución real controlada con Google Chrome `158.0.8127.108` (`--headless=new` + Chrome DevTools Protocol sobre perfil temporal aislado), validando `0` errores JS/HTTP, dimensiones reales de `<canvas>`, renderizado no vacío de `XAUUSD`, `NAS100`, cambios `M1/M5/M15/H1`, curvas Equity/Drawdown, reconstrucción histórica (`BUY` y `SELL`) con niveles, SL/TP, cuadros de riesgo/beneficio y exportaciones PNG (`M15`/`M1`) + ZIP visual (`34` imágenes + CSV/JSON).
2. **Limitación nativa de la biblioteca Python `MetaTrader5` para calendario y sesiones**:
   - Confirmado empíricamente: el paquete Python `MetaTrader5==5.0.5370` no expone `CalendarValueHistory` ni `SymbolInfoSessionTrade`.
   - Solución implementada: consumo por defecto del calendario gratuito `https://nfs.faireconomy.media/ff_calendar_thisweek.json` (con verificación estricta de vigencia y cobertura semanal) y provisión del adaptador MQL5 `mql5/NanoLiquidityCalendarExporter.mq5` para exportar calendario y sesiones nativas desde el terminal cuando el operador lo desee.
3. **Rollover del feed semanal de noticias en fines de semana**:
   - Si entre el cierre del viernes y la apertura del domingo el proveedor `ff_calendar_thisweek.json` aún conserva la semana saliente y `ff_calendar_nextweek.json` devuelve `404` (observado empíricamente el 2026-12-06 a las 04:05 UTC), la política de cobertura marcará `COVERAGE_MISSING` y bloqueará nuevas entradas hasta que la semana entrante esté disponible.
4. **Cierres anticipados ad-hoc del broker**:
   - Sin el adaptador MQL5 activo en el terminal, cierres anticipados extraordinarios no incluidos en el calendario estándar estadounidense (`us_known_early_close_ny`) requieren declararse en `config.json -> weekly_close.early_closes` (o activarse automáticamente al detectar `trade_mode == 3 CLOSEONLY`).
5. **Swaps y deslizamientos reales**:
   - Los swaps futuros en operaciones multi-jornada y el slippage real ante gaps de mercado no son determinables con exactitud previa; el cálculo pre-envío usa `slippage_buffer_ticks` y `predictable_swap_days` como estimaciones conservadoras documentadas.
6. **Pruebas de envío real de órdenes DEMO**:
   - No se enviaron órdenes reales a la cuenta DEMO durante el desarrollo ni la auditoría (prohibido sin autorización expresa del propietario). Las rutas de envío, fills parciales, respuestas inciertas y cierres correctivos fueron probadas contra `FakeMT5Gateway`.
7. **Profundidad histórica de M1, Ticks y Contratos Históricos en Pepperstone-Demo**:
   - Confirmado empíricamente mediante descarga completa: `H1/M15/M5` alcanzan desde `2014-01-01` hasta `2026-12-04`, pero `M1` alcanza ~1.000.000 de velas (`2024-02-07` → `2026-12-04`) y los **ticks Bid/Ask reales** solo existen desde **`2026-08-28`** (~98.36 días hasta `2026-12-04`).
   - En cualquier corrida anterior al `2026-08-28`, el broker virtual marca automáticamente las operaciones como **`UNVERIFIABLE`** ante ausencia de ticks reales (y ante ambigüedad SL/TP en una misma vela aplica cierre conservador sin inventar ganadores).
   - La ventana conjunta verificable de máxima fidelidad (velas + ticks reales + calendario histórico) queda acotada a **`2026-08-28T13:21:26 UTC` → `2026-12-04T21:54:59 UTC` (`98.36 días`)**.
   - Asimismo, MetaTrader 5 no provee historial retroactivo de cambios antiguos de especificaciones/comisiones/swaps por fecha; las especificaciones capturadas desde el servidor en la fecha actual se guardan en `specs/<SYM>.json` con advertencia explícita para períodos anteriores.
8. **Horario de negociación por sesión en fechas históricas muy antiguas (2014–2016)**:
   - Se detectaron discontinuidades marcadas en `manifest.sqlite3` sobre bloques de 2014–2016 donde el broker cerraba distinto en feriados o ventanas de mantenimiento previas a la estandarización `16:54–18:00 NY`. En el período de alta fidelidad Ago–Dic 2026 hubo `0` discontinuidades intradía afectando operaciones (`0` días excluidos de los `85` días operativos válidos).
9. **Paridad empírica con sesiones DEMO reales prolongadas**:
   - La auditoría de paridad determinista (`verify_trace_parity`) fue verificada con `0` discrepancias sobre una sesión grabada completa con `FakeMT5Gateway`. Cuando el usuario autorice operación en `MONITOR_ONLY` o `DEMO_ORDERS` con grabación de trazas (`ParityRecorder`), podrá validarse adicionalmente contra jornadas reales extendidas de MT5.
