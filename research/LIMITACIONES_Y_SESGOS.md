# Registro de Limitaciones, Sesgos Auditados y Controles de Calidad

Una investigación cuantitativa seria debe documentar con igual claridad lo que no pudo medirse, los artefactos que fueron corregidos y los sesgos evitados.

---

## 1. Limitaciones de Datos e Infraestructura

1. **Ausencia de ticks Bid/Ask reales antes del 28/08/2026:**
   - Para `RESEARCH` (feb 2024 – dic 2025) y `RESERVED_HOLDOUT` (ene – jul 2026) solo existen velas M1 (con `spread` mediano por barra en puntos), no secuencias tick-by-tick.
   - *Mitigación aplicada:* Se midió empíricamente el error OHLC vs Tick real en los `55.396` eventos de `EXPOSED_TICK_DIAGNOSTIC` (`99.31%` / `99.16%` de acuerdo a `2.0R`, `<0.24%` ambigüedad intrabarra) y se aplicaron pruebas de estrés de spread a `1.5x` y `2.0x`. No obstante, durante noticias USD de alto impacto (`USD_HIGH_NEWS_30M`), la ambigüedad intrabarra sube `10x–15x` (`1.06%–2.02%`) y las expansiones momentáneas de spread pueden superar `2.0x`.
2. **Inexistencia de volumen real centralizado ni VWAP institucional en CFDs:**
   - Zarattini, Aziz y Barbon (2024) utilizan volumen real y VWAP de SPY en horario regular (`09:30–16:00 NY`) para filtrar falsos rompimientos. Pepperstone provee únicamente `tick_volume` sintético y opera en sesión extendida CFD. Esta brecha es la explicación principal de por qué la versión standalone de `Noise Area` no replicó en `RESERVED_HOLDOUT`.
3. **Años 2014–2017 excluidos del análisis detallado:**
   - `2014` (`259` barras M5), `2015` (`258–259` barras M5) y `2016` (`~5.130` barras M5) tienen cobertura incompleta en el almacén local, y `M1` comienza recién en febrero de 2024. La serie `2018–2023` solo sirve para análisis macro en `M5–H4`, no para microestructura M1 ni calibración Bid/Ask.
4. **Horizonte de trayectorias acotado a `120 min`:**
   - En eventos de stop muy amplio (`H4` o `D1`), `1%–4.8%` de las operaciones quedan abiertas al minuto `120` (`open_end_2r_pct`, resueltas en nuestra medición como no ganadoras dentro de la ventana, conservador para TP altos pero sesgado ligeramente hacia abajo en horizontes largos).

---

## 2. Sesgos Detectados, Corregidos o Evitados Durante la Investigación

1. **Sesgo de supervivencia corregido en la primera corrida (`CHUNG_BELLOTTI_REPLICA`):**
   - *Hallazgo interno:* En la ejecución inicial del pipeline, `build_chung_bellotti_levels()` actualizaba `status = "EXPIRED"/"PENETRATED"` sobre todo 2024–2026 *antes* de pasar los niveles a `scan_events_causal()`, lo que filtraba únicamente niveles futuros que nunca habían expirado (`N=29`). Además, las particiones compartían estado mutable de rebotes.
   - *Corrección verificada:* Se restauró el estado inicial limpio de todas las zonas CB (`ACTIVE`, `0` rebotes, `0` penetraciones) al construir el inventario y se clonó profundamente cada objeto de nivel antes de escanear cada partición (`RESEARCH`, `RESERVED_HOLDOUT`, `EXPOSED_TICK_DIAGNOSTIC`). Todas las cifras de este informe provienen exclusivamente de la segunda ejecución limpia post-corrección (`run_summary.json` del `2026-12-07T14:24:01Z`).
   - *Nota sobre `levels_summary.csv`:* Dicho archivo resume la tabla estática `detected_levels.parquet` en el instante previo a simular cada partición, por lo que registra `avg_prev_bounces = 0.0`; la memoria dinámica real de rebotes y penetraciones se reporta fielmente en `research_by_prev_bounces.csv` y `research_by_prev_penetrations.csv`.
2. **Trampa de deriva macro `BUY > SELL` en 2024–2025:**
   - `XAUUSD` subió `+27.11%` (2024) y `+64.26%` (2025) y luego retrocedió `-12.33%` (ene–dic 2026). Haber elegido filtros `BUY-only` basándose en `RESEARCH` habría colapsado en `RESERVED_HOLDOUT` donde `SELL` superó a `BUY` en todos los escenarios.
3. **Problema de multiplicidad de comparaciones (Data Snooping):**
   - Al desagregar simultáneamente cientos de combinaciones `(símbolo x escenario x tipo_nivel x sesión x tendencia)`, por puro azar algunas celdas pequeñas (`N=10–40`) aparecen positivas (`PDH` en `XAUUSD B`: `N=41` en 22.5 meses; `H4_SWING_HIGH` en `NAS100 D`: `N=27`). Por ello exigimos preregistro con límite inferior `IC 95% > 0`, mínimo muestral `N >= 40` y validación de un solo disparo en `RESERVED_HOLDOUT`. Bajo este rigor, el sistema confirma **carencia de edge robusto masivo en M1** y señala únicamente candidatos HTF (`H1/H4/Daily` en `D`/`B`) con potencia muestral todavía limitada que requerirían diseño estructural antes de cualquier prueba en motor.
4. **Inmutabilidad del motor V1.2:**
   - Ningún archivo de `nanoliquidity/`, `static/`, `config.json` (`MONITOR_ONLY`), ni los historiales `bt_*` o Parquets originales fueron modificados en absoluto durante toda la investigación.
