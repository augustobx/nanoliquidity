# Limitaciones Conocidas — NanoLiquidity V1.0

1. **Inspección visual en navegador Chrome (`BLOCKED` en esta sesión)**:
   - La automatización de navegador (`DevToolsActivePort`) no estaba habilitada en el Chrome local durante la auditoría, por lo que no se pudieron capturar capturas de pantalla reales de la interfaz ni verificar visualmente el renderizado de Canvas 2D / Lightweight Charts en Chrome vivo. Todos los endpoints HTTP, WebSocket `/ws/live`, políticas CSP y archivos estáticos (`index.html`, `app.js`, `charts.js`, `login_scene.js`, `lightweight-charts.js`, `logo-nanolabs.svg`) sí fueron servidos y validados mediante `TestClient`.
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
