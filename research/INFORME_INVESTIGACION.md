# Informe Cuantitativo: Soportes, Resistencias, Liquidez y Momentum Intradía en XAUUSD y NAS100

**Proyecto:** `C:\NanoLabs\NanoLiquidity` (Estrategia V1.2.0 congelada durante la investigación)  
**Fecha:** 2026-12-07  
**Naturaleza del estudio:** Investigación observacional causal por estudio de eventos, trayectorias y barreras netas (sin optimizar parámetros ni modificar la estrategia V1.2).  

---

## 1. Resumen Ejecutivo y Conclusión Científica Principal

1. **Veredicto central (resultado negativo robusto en señales genéricas):** Evaluadas **93.891 oportunidades independientes** (desagrupadas a `>=30 min`) de un total de **368.319 eventos detectados** en `RESEARCH` (febrero 2024 – diciembre 2025), **ninguno de los cuatro escenarios genéricos evaluados sin filtros (`A_BOUNCE_SR`, `B_BREAKOUT_RETEST`, `C_SWEEP_RECLAIM`, `D_BREAKOUT_CONTINUATION`) posee esperanza neta positiva en ningún objetivo R (`1.0R` a `4.0R`) en `XAUUSD` ni en `NAS100`**. Todos presentan límite superior del intervalo de confianza Bootstrap diario al 95% estrictamente inferior a cero en `2.0R`.
2. **Descomposición del fracaso histórico (por qué sufrieron V1.0–V1.2):** En `A_BOUNCE_SR` y `B_BREAKOUT_RETEST`, el stop promedio sobre estructura M1 es sumamente estrecho (`1.47–1.72 USD` en `XAUUSD`; `11.06–12.07 pts` en `NAS100`). Con un spread+comisión combinado de `0.163R–0.202R` por operación, **la fricción de ejecución consume prácticamente la totalidad de cualquier micro-edge bruto (~`0.00R` a `+0.02R`), hundiendo la esperanza neta entre `-0.153R` y `-0.204R`**.
3. **Evidencia microestructural favorable a rupturas / sweeps frente a rebotes ciegos:** En línea con el mecanismo de cascadas de stop-loss documentado por **Carol Osler (SR125 / 2003)**, tanto `D_BREAKOUT_CONTINUATION` (`-0.0588R` `NAS100`, `-0.0758R` `XAUUSD` en 2.0R) como `C_SWEEP_RECLAIM` (`-0.0873R` `NAS100`, `-0.1161R` `XAUUSD`) superan sistemáticamente a `A_BOUNCE_SR` (`-0.1534R` / `-0.1625R`) y `B_BREAKOUT_RETEST` (`-0.1675R` / `-0.2041R`). Más aún, intentar rebotes sobre `M15_EQUAL_HIGHS/LOWS` produce pérdidas severas (`-0.3425R` en `NAS100`, `-0.2676R` en `XAUUSD`) por barridos continuos (`MAE 120m ~ 8.6–9.9R`).
4. **Réplica causal de Chung & Bellotti (2021):** La réplica estricta sin sesgo de supervivencia ni desplazamiento retrospectivo (`CB_M15` + `CB_H1`, `27.671` zonas totales) obtiene resultados negativos similares a las estructuras NanoLiquidity (`-0.1426R` en `NAS100` y `-0.1832R` en `XAUUSD` en `A_BOUNCE_SR` a 2R), pero confirma dos propiedades cualitativas del estudio original: (a) niveles con **1 rebote previo** superan a niveles vírgenes (`0`) y a niveles desgastados (`2+`) en `XAUUSD` (`-0.1012R` vs `-0.1623R` / `-0.1652R`), y (b) zonas demasiado recientes (`<4h`) son las más débiles frente a zonas de `4–72h`.
5. **Momentum Intradía de Zarattini, Aziz y Barbon (2024):** Como estrategia standalone sobre CFDs sin volumen real de exchange ni VWAP institucional (solo `tick_volume`), la `Noise Area` (`sigma_14d`) mostró una ligera deriva positiva en `RESEARCH` (`+0.0399R` en `XAUUSD`, `N=262`; `+0.0348R` en `NAS100`, `N=266`), pero **fracasó al replicarse fuera de muestra en `RESERVED_HOLDOUT` ene–jul 2026** (`-0.0792R` en `XAUUSD`, `N=78`; `-0.0587R` en `NAS100`, `N=92`). Sin embargo, **como filtro de régimen**, operar en `NAS100` dentro de RTH (`INSIDE_NOISE` o `MOMENTUM_ALIGNED`) reduce las pérdidas en >50% y sitúa `NAS100 C_SWEEP_RECLAIM MOMENTUM_ALIGNED` en `+0.0205R` (y `D_BREAKOUT_CONTINUATION` en `+0.0160R`), principalmente al evitar spreads nocturnos que triplican su peso en R fuera de RTH.
6. **Subseñales candidatas y disciplina de Holdout:** Bajo preregistro estricto (`exp_2_0r_ci_lo > 0` o `exp_4_0r_ci_lo > 0`, `N >= 40`), **solo 1 hipótesis** superó el umbral en `RESEARCH`: `XAUUSD B_BREAKOUT_RETEST` sobre niveles diarios (`DAILY` = `PDH/PDL`, `N=41`, `exp_2R=+0.493R`, `exp_4R=+0.7766R`, `IC 95% 4R [+0.0515, +1.463]`). En `RESERVED_HOLDOUT` (`N=19`), replicó positivo en `4.0R` (`+0.2836R`, `26.32%`), pero cayó a `-0.0797R` en `2.0R` (muestra pequeña e insuficiente). De forma exploratoria, **`XAUUSD D_BREAKOUT_CONTINUATION` sobre `H1_STRUCTURE`** obtuvo `+0.1482R` a `2R` y `+0.2883R` a `4R` en `RESEARCH` (`N=229`, rozando `IC lo = -0.0048R`), y replicó con fuerza en `RESERVED_HOLDOUT` (`+0.2093R` a `2R`, `+0.2589R` a `4R`, `N=79`); no así en `NAS100` (`-0.2308R` en holdout).
7. **Trampa direccional detectada a tiempo:** En 2024–2025, `BUY` superó a `SELL` en los 4 escenarios de `XAUUSD` debido a la tendencia alcista secular del oro (`+27.11%` en 2024 y `+64.26%` en 2025). En ene–jul 2026 (`XAUUSD -12.33%`), **`SELL` superó a `BUY` en los 4 escenarios**, demostrando que sesgos direccionales fijos capturan deriva macro temporal, no edge estructural invariante.

---

## 2. Inventario Histórico, Particiones Estrictas y Calibración OHLC vs Ticks (Fases 1 y 5)

### 2.1 Cobertura real verificada en `C:\NanoLabs\NanoLiquidity\data\history`

| Activo / Serie | Cobertura total archivos | Años completos verificables | Años incompletos / parciales excluidos | Total barras / eventos |
| :--- | :--- | :--- | :--- | :--- |
| `XAUUSD M1` | `2024-02-07T14:30:00Z` -> `2026-12-04T21:55:00Z` | `2024, 2025, 2026` | Ninguno | `1.001.374` |
| `NAS100 M1` | `2024-02-07T07:55:00Z` -> `2026-12-04T21:55:00Z` | `2024, 2025, 2026` | Ninguno | `1.000.000` |
| `XAUUSD M5 / M15` | `2014-01-01` -> `2026-12-04` | `2018–2026` | `2014` (`259`), `2015` (`258`), `2016` (`5.129`), `2017` (`41.680 M5`) | `679.798 M5` / `232.288 M15` |
| `NAS100 M5 / M15` | `2014-01-01` -> `2026-12-04` | `2018–2026` | `2014` (`259`), `2015` (`259`), `2016` (`5.143`), `2017` (`41.838 M5`) | `675.779 M5` / `231.094 M15` |
| `XAUUSD H1` / `H4_CAUSAL` | `2014-01-01` -> `2026-12-04` | `2016–2026` | `2014` (`259`), `2015` (`258`) | `64.285 H1` / `17.248 H4` (`16.542` completas) |
| `NAS100 H1` / `H4_CAUSAL` | `2014-01-01` -> `2026-12-04` | `2016–2026` | `2014` (`259`), `2015` (`259`) | `64.165 H1` / `17.182 H4` (`16.475` completas) |
| `XAUUSD TICKS` | `2026-08-28T13:21:26Z` -> `2026-12-04T21:54:59Z` | Ventana `98.36` días | Estado `CON_HUECOS` (`3` huecos confirmados, `99.99%` cobertura M1) | `38.298.478` ticks |
| `NAS100 TICKS` | `2026-08-28T13:21:26Z` -> `2026-12-04T21:54:59Z` | Ventana `98.36` días | Estado `CON_HUECOS` (`3` huecos confirmados, `99.99%` cobertura M1) | `20.854.464` ticks |
| `USD_CALENDAR` | `2014-01-01` -> `2027-01-01` | `2014–2026` | Ninguno | `75.594` eventos (`3.200` USD High-Impact `2024–2026`) |

*Nota causal H4:* Construida desde velas `H1` cerradas alineadas a bloques de 4 horas del reloj del servidor MT5 (`confirmed_at_utc = close_time` de la última barra H1 constituyente), garantizando cero lookahead intrabloque.

### 2.2 Segregación Cronológica Estricta

- **`RESEARCH` (`2024-02-15` -> `2025-12-31`, `586` días operativos):** Muestra principal M1/M5/M15/H1/H4 pre-2026 (`368.319` eventos brutos / `93.891` independientes).
- **`RESERVED_HOLDOUT` (`2026-01-01` -> `2026-07-31`, `182` días operativos):** Totalmente virgen y previa a agosto 2026, bloqueada durante la exploración y evaluada una única vez sobre reglas congeladas (`117.877` eventos brutos / `29.870` independientes).
- **`EXPOSED_TICK_DIAGNOSTIC` (`2026-08-28` -> `2026-12-04`):** Ventana ya expuesta durante V1.0–V1.2; **excluida de cualquier validación out-of-sample**, empleada únicamente para calibrar M1 OHLC frente a ticks Bid/Ask reales (`55.396` eventos).
- **`EXTENDED_MACRO_M5_H4` (`2018-01-01` -> `2023-12-31`):** Referencia macro de volatilidad y retornos anuales H1 para contextualizar cambios de régimen (`annual_macro_regime_2018_2026.csv`).

### 2.3 Calibración Ticks Bid/Ask Reales vs Velas OHLC M1 (`tick_vs_ohlc_calibration.csv`)

En `EXPOSED_TICK_DIAGNOSTIC` (`55.396` eventos totales), comparando la evaluación causal sobre ticks Bid/Ask reales contra nuestra regla conservadora `SL-first` sobre velas M1:

| Símbolo | Eventos calibrados | Spread medio OHLC | Spread medio Tick | Ambigüedad intrabarra 2.0R | Acuerdo Tick vs OHLC (2.0R) | Win Rate Tick 2.0R | Win Rate OHLC 2.0R |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `XAUUSD` | `27.223` | `0.10568` | `0.12213` | `0.19%` | **`99.31%`** | `30.76%` | `30.86%` |
| `NAS100` | `28.173` | `1.00001` | `1.01747` | `0.23%` | **`99.16%`** | `31.42%` | `31.35%` |

**Conclusión metodológica:** La evaluación M1 OHLC con resolución conservadora `SL-first` replica la ejecución real tick-by-tick Bid/Ask en **más del 99.1% de los casos**, validando el uso de M1 OHLC en `RESEARCH` (2024–2025) y `RESERVED_HOLDOUT` (ene–jul 2026) donde no existen ticks almacenados. El spread Bid/Ask real medio es ligeramente superior al OHLC mediano (`+15.6%` en `XAUUSD`, `+1.7%` en `NAS100`), motivo por el cual incluimos pruebas de estrés `1.5x` y `2.0x`.

---

## 3. Resultados Agregados de los 4 Escenarios (Fases 3 y 5)

Definición homogénea en [phase3_events_and_momentum.py](file:///C:/NanoLabs/NanoLiquidity/research/phase3_events_and_momentum.py) y [phase5_paths.py](file:///C:/NanoLabs/NanoLiquidity/research/phase5_paths.py): entradas al cierre de la barra M1 gatillo más spread real y comisión (`$7.34/lote` en `XAUUSD`; `$0/lote` en `NAS100`), con barreras netas medidas hasta `120 min` y desagrupado `is_independent` con separación mínima de `30 min` por `(symbol, scenario, direction)`.

![Esperanza neta por escenario en RESEARCH](outputs/charts/01_expectancy_overall_by_scenario.png)

### 3.1 Tabla Maestra en `RESEARCH` (`2024-02-15` – `2025-12-31`, `research_overall.csv`)

| Activo | Escenario | N Bruto | N Indep. | Riesgo medio | Fricción (`Spread+Comm`) | `ret 60m` | `MFE / MAE 120m` | `p(1R)` | `exp(1R)` | `p(2R)` | `exp(2R) [IC 95%]` | `exp(3R)` | `exp(4R)` | `exp(2R) 1.5x Spread` |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `NAS100` | `A_BOUNCE_SR` | `110.666` | `23.771` | `12.07` | `0.1631R` | `-0.180R` | `4.58 / 4.90` | `41.90%` | `-0.1619` | `28.22%` | **`-0.1534`** `[-0.168, -0.135]` | `-0.1595` | `-0.1700` | `-0.2097` |
| `NAS100` | `B_BREAKOUT_RETEST` | `9.782` | `3.993` | `11.06` | `0.1903R` | `-0.188R` | `5.48 / 5.83` | `40.02%` | `-0.1996` | `27.75%` | **`-0.1675`** `[-0.210, -0.128]` | `-0.1405` | `-0.1310` | `-0.2239` |
| `NAS100` | `C_SWEEP_RECLAIM` | `45.133` | `12.697` | `21.95` | `0.0890R` | `-0.083R` | `2.79 / 2.96` | `45.26%` | `-0.0947` | `30.42%` | **`-0.0873`** `[-0.112, -0.065]` | `-0.0974` | `-0.1092` | `-0.1267` |
| `NAS100` | `D_BREAKOUT_CONT` | `21.435` | `5.750` | `27.51` | `0.0862R` | `-0.097R` | `2.18 / 2.36` | `46.00%` | `-0.0800` | `31.37%` | **`-0.0588`** `[-0.099, -0.021]` | `-0.0790` | `-0.0904` | `-0.0901` |
| `XAUUSD` | `A_BOUNCE_SR` | `111.686` | `24.987` | `1.72` | `0.1627R` | `-0.184R` | `4.33 / 4.59` | `43.03%` | `-0.1761` | `29.40%` | **`-0.1625`** `[-0.177, -0.145]` | `-0.1646` | `-0.1703` | `-0.1998` |
| `XAUUSD` | `B_BREAKOUT_RETEST` | `9.812` | `4.109` | `1.47` | `0.2022R` | `-0.296R` | `5.74 / 5.88` | `42.18%` | `-0.2028` | `28.40%` | **`-0.2041`** `[-0.251, -0.166]` | `-0.1877` | `-0.1817` | `-0.2471` |
| `XAUUSD` | `C_SWEEP_RECLAIM` | `40.545` | `13.020` | `3.04` | `0.0898R` | `-0.121R` | `2.56 / 2.72` | `45.41%` | `-0.1108` | `30.27%` | **`-0.1161`** `[-0.141, -0.095]` | `-0.1244` | `-0.1199` | `-0.1397` |
| `XAUUSD` | `D_BREAKOUT_CONT` | `19.260` | `5.564` | `3.63` | `0.0806R` | `-0.118R` | `2.30 / 2.41` | `47.38%` | `-0.0699` | `31.56%` | **`-0.0758`** `[-0.110, -0.038]` | `-0.0658` | `-0.0583` | `-0.0971` |

![Fricción de ejecución vs edge bruto implícito](outputs/charts/02_friction_vs_implied_gross_2r.png)

### 3.2 Diagnóstico de Fricción vs Volatilidad (`RESEARCH` vs `RESERVED_HOLDOUT`)

En `RESERVED_HOLDOUT` (ene–jul 2026), la volatilidad H1 casi se duplicó (`XAUUSD` ATR mediano pasó de `10.12` en 2025 a `18.98` en 2026; `NAS100` de `62.30` a `97.07`). Esto **duplicó/triplicó el ancho de stop estructural** (`XAUUSD A`: `1.72 -> 4.50 USD`; `NAS100 A`: `12.07 -> 18.20 pts`), reduciendo a la mitad el costo relativo en R (`XAUUSD A` fricción `0.1627R -> 0.0739R`, `NAS100 C` `0.0890R -> 0.0525R`). Consecuentemente, la esperanza neta mejoró en los 8 pares `(símbolo, escenario)` en `RESERVED_HOLDOUT` (`XAUUSD A`: `-0.1625R -> -0.0876R`; `NAS100 C`: `-0.0873R -> -0.0251R`; `NAS100 B`: `-0.1675R -> -0.0658R`), confirmando mecánicamente que **stops micro en M1 amplifican artificialmente el arrastre de spread y comisión**.

---

## 4. Comparación Metodológica y Estratificación (Fase 4)

### 4.1 Origen de Niveles: `CHUNG_BELLOTTI_REPLICA` vs `NANOLQ` y Efecto Temporalidad

![Comparación por categoría de nivel A vs D](outputs/charts/03_level_categories_a_vs_d.png)

1. **Paridad negativa en rebotes (`A_BOUNCE_SR`):** Eliminado el sesgo de supervivencia, `CHUNG_BELLOTTI_REPLICA` (`CB_M15`+`CB_H1`), `NANOLQ_ADAPTED` y `NANOLQ_ORIGINAL` convergen prácticamente al mismo resultado en rebotes (`NAS100`: `-0.1426R`, `-0.1573R`, `-0.1502R`; `XAUUSD`: `-0.1832R`, `-0.1506R`, `-0.1754R` en `2.0R`).
2. **`M15_EQUAL_LEVELS` es la peor categoría para operar en contra:** Tanto en `A_BOUNCE_SR` (`NAS100 -0.3425R`, `XAUUSD -0.2676R`) como en `C_SWEEP_RECLAIM` (`NAS100 -0.2719R`, `XAUUSD -0.1667R`), las zonas de máximos/mínimos iguales en M15 tienen stops mínimos (`0.82 USD` / `6.09 pts`), costes `>0.24R–0.32R` y sufren barridos violentos (`MAE 120m = 9.36R–9.89R`). Este patrón negativo se replicó fielmente en `RESERVED_HOLDOUT` (`NAS100 A -0.3363R`).
3. **Superioridad relativa de estructura `H1` / `H4` / `DAILY` en rupturas y retests:**
   - En `D_BREAKOUT_CONTINUATION`, las rupturas de `H1_STRUCTURE` lograron esperanza bruta y neta positiva en ambos activos en `RESEARCH`: `XAUUSD H1_STRUCTURE` (`N=229`, `exp_2R=+0.1482R [-0.0427, +0.3263]`, `exp_4R=+0.2883R [-0.0048, +0.5838]`, `p_1R=55.46%`) y `NAS100 H1_STRUCTURE` (`N=239`, `exp_2R=+0.0921R [-0.0681, +0.3054]`). Sin embargo, en `RESERVED_HOLDOUT`, **`XAUUSD H1_STRUCTURE D` replicó positivo (`N=79`, `exp_2R=+0.2093R`, `exp_4R=+0.2589R`)**, mientras **`NAS100 H1_STRUCTURE D` cayó a `-0.2308R` (`N=78`)**.
   - En `XAUUSD B_BREAKOUT_RETEST`, niveles diarios (`DAILY = PDH/PDL`) registraron `exp_2R=+0.493R` y `exp_4R=+0.7766R` (`N=41`) en `RESEARCH`, pasando el preregistro formal.

### 4.2 Memoria y Antigüedad de Soportes/Resistencias (Chung & Bellotti, 2021)

![Rebotes previos y antigüedad de niveles](outputs/charts/06_prev_bounces_and_level_age.png)

- **Rebotes previos (`research_by_prev_bounces.csv`):** En `XAUUSD A_BOUNCE_SR`, niveles con **`1` rebote previo** obtienen mejor tasa de `1R` (`46.73%`) y menor pérdida (`exp_2R=-0.1012R`) que niveles vírgenes (`0`: `42.47%`, `-0.1623R`) o sobre-testeados (`2+`: `42.98%`, `-0.1652R`), reproduciendo direccionalmente el efecto de validación inicial de Chung & Bellotti junto con la saturación posterior al segundo toque. En `NAS100` la mejora a partir de `1+` rebotes existe (`0 -> 2+` en `A`: `-0.1807R -> -0.1460R`), pero sigue siendo netamente perdedora.
- **Penetraciones previas (`research_by_prev_penetrations.csv`):** En `A_BOUNCE_SR` y `C_SWEEP_RECLAIM`, los niveles ya penetrados (`1+_PENS`) en realidad muestran menos pérdidas que `0_PENS` (`NAS100 C`: `-0.0791R` vs `-0.1348R`), lo cual refleja que muchos niveles activos con `1+` penetración han pasado a actuar en inversión de polaridad (`flip`).
- **Antigüedad (`research_by_level_age.csv`):** Zonas con menos de `4h` de vida exhiben el peor comportamiento en rebotes (`NAS100 A <4h: -0.1837R`; `XAUUSD A <4h: -0.1698R`) frente a ventanas intermedias (`4-24h` o `24-72h`), mientras zonas `>72h` decaen en `XAUUSD` (`A: -0.1880R`, `C: -0.1340R`).

### 4.3 Sesiones, Volatilidad, Alineación de Tendencia, Noticias USD y Confluencias

- **Sesiones (`research_by_session.csv`):** `NY_AM` es sistemáticamente el régimen menos adverso (por amplitud de rango y reducción del coste relativo en R a `0.029R–0.089R`): `NAS100 C NY_AM` obtiene `-0.0125R` (`p_1R=48.83%`), `NAS100 D NY_AM` `+0.0197R` (`p_1R=50.22%`, `N=912`), y `XAUUSD C NY_AM` `-0.0585R`. `ASIA` y `OFF_HOURS` muestran las peores expectativas en `A/B` (`-0.18R` a `-0.25R`).
- **Volatilidad (`research_by_volatility.csv`):** Regímenes de baja volatilidad (`LOW`) empeoran los escenarios de rebote/retest (`XAUUSD B LOW -0.2365R` vs `HIGH -0.1591R`; `NAS100 D HIGH -0.0115R` vs `LOW -0.0819R`), de nuevo por compresión del denominador SL frente al spread fijo.
- **Tendencia H1 (`research_by_trend_alignment.csv`):** A favor de tendencia (`WITH_TREND`) mejora ligeramente `B` y `D` en `NAS100` (`D WITH_TREND: +0.0051R` a `2R` vs `SIDEWAYS -0.1295R`), pero en `XAUUSD A_BOUNCE_SR` los rebotes `COUNTER_TREND` (`-0.1128R`) superaron a `WITH_TREND` (`-0.2026R`) debido a que en un rally alcista fuerte (`2024–2025`), los pullbacks contra resistencias tendían a romperse y los suelos a rebotar.
- **Calendario Económico USD High-Impact (`research_by_usd_news.csv`):** Operar en la ventana de `[-30m, +30m]` alrededor de `3.200` noticias USD de alto impacto dispara la ambigüedad intrabarra `10x–15x` (`0.17% -> 2.02%` en `NAS100 A`; `0.09% -> 1.06%` en `XAUUSD A`), duplica MFE/MAE (`~8.0–8.8R`) y empeora los objetivos extendidos (`NAS100 A 3R: -0.156R -> -0.261R`; `XAUUSD D 4R: -0.046R -> -0.327R`).
- **Confluencias múltiples (`research_by_confluence.csv`):** Tener `5+` confluencias coincide con stops algo más amplios (`13.55 vs 10.17 pts` en `NAS100 A`) y reduce levemente las pérdidas en `NAS100` (`D 5+: -0.0368R` vs `3-4: -0.1134R`), pero **no convierte en positiva ninguna serie** y en `XAUUSD B` incluso empeora (`5+: -0.2516R`).

### 4.4 Inestabilidad Direccional `BUY vs SELL` (`2024–2025` vs `Ene–Jul 2026`)

![Inversión direccional BUY vs SELL entre RESEARCH y HOLDOUT](outputs/charts/04_direction_regime_flip_research_vs_holdout.png)

En `RESEARCH` (`XAUUSD +27.1%` en 2024 y `+64.3%` en 2025), **`BUY` venció a `SELL` en los 4 escenarios** (p. ej. `D_BREAKOUT`: `BUY -0.0398R / 4R +0.0470R` vs `SELL -0.1203R / -0.1889R`). En `RESERVED_HOLDOUT` (`XAUUSD -12.3%`), la relación **se invirtió exactamente en los 4 escenarios** (`D_BREAKOUT`: `SELL -0.0061R` vs `BUY -0.1306R`; `C_SWEEP`: `SELL -0.0327R` vs `BUY -0.1313R`). Este hallazgo invalida cualquier regla que privilegie compras o ventas de forma estática por "rendimiento histórico 2024–2025".

### 4.5 Estudio de Momentum Intradía (`Noise Area` de Zarattini, Aziz y Barbon)

![Noise Area standalone y efecto filtro](outputs/charts/05_noise_area_standalone_and_filter.png)

| Símbolo | Partición | Trades | `Buy / Sell` | Win Rate | `mean_net_r` | `sum_net_r` | `BUY mean_net_r` | `SELL mean_net_r` |
| :--- | :--- | ---: | :---: | ---: | ---: | ---: | ---: | ---: |
| `XAUUSD` | `RESEARCH` | `262` | `155 / 107` | `27.86%` | `+0.0399` | `+10.46` | `+0.0447` | `+0.0330` |
| `XAUUSD` | `RESERVED_HOLDOUT` | `78` | `43 / 35` | `24.36%` | **`-0.0792`** | `-6.18` | `-0.0441` | `-0.1222` |
| `XAUUSD` | `EXPOSED_TICK_DIAG` | `38` | `11 / 27` | `23.68%` | `-0.1256` | `-4.77` | `-0.4330` | `-0.0003` |
| `NAS100` | `RESEARCH` | `266` | `135 / 131` | `24.81%` | `+0.0348` | `+9.25` | `-0.0147` | `+0.0857` |
| `NAS100` | `RESERVED_HOLDOUT` | `92` | `48 / 44` | `21.74%` | **`-0.0587`** | `-5.40` | `-0.0290` | `-0.0910` |
| `NAS100` | `EXPOSED_TICK_DIAG` | `40` | `22 / 18` | `27.50%` | `+0.0520` | `+2.08` | `-0.1470` | `+0.2952` |

**Interpretación rigurosa:** Sin volumen real de exchange ni VWAP intradía (que son pilares del paper original en ETF SPY), la señal pura de ruptura del límite de ruido `sigma_14d` no sobrevive fuera de muestra en CFDs de Pepperstone (`-0.0792R` y `-0.0587R` en holdout), pero sí aporta contexto de **sesión RTH y ausencia de extensión extrema** como filtro de exclusión nocturna (`research_by_noise_area.csv`).

---

## 5. Evaluación Fuera de Muestra de Hipótesis Preregistradas (Fase 6)

En [phase6_stats.py](file:///C:/NanoLabs/NanoLiquidity/research/phase6_stats.py) se congelaron únicamente subconjuntos de `RESEARCH` con `n_independent >= 40` cuyo límite inferior Bootstrap IC 95% fuera positivo (`>0`) en `2R` (y sobreviviera `1.5x` spread) o `4R`:

- **Única hipótesis congelada:** `SCENARIO_LEVEL_CAT:symbol=XAUUSD|scenario=B_BREAKOUT_RETEST|level_category=DAILY` (`PDH`/`PDL`).
  - **`RESEARCH` (`N=41`, `0.07/día`):** `p_1R=60.98%`, `p_2R=51.22%`, `exp_2R=+0.4930R` (`IC [-0.0077, +0.9165]`), `exp_4R=+0.7766R` (`IC [+0.0515, +1.4630]`).
  - **`RESERVED_HOLDOUT` (`N=19`, `0.104/día`):** `p_1R=47.37%`, `p_2R=31.58%`, `exp_2R=-0.0797R` (`IC [-0.5656, +0.5602]`), `p_4R=26.32%`, **`exp_4R=+0.2836R`** (`IC [-0.5200, +1.3407]`).
  - **Juicio científico:** Aunque el algoritmo marca `holdout_replicated_positive=true` por el resultado a `4R`, el tamaño muestral es demasiado reducido (`19` operaciones en 7 meses), el resultado a `2R` fue negativo (`-0.0797R`) y todo el intervalo de confianza cruza ampliamente el cero (`[-0.52, +1.34]`). **No constituye evidencia suficiente por sí sola para fundamentar un bot entero.**

---

## 6. Hipótesis Concretas para Evaluación Externa y Recomendaciones Previas a V1.3

La investigación no encontró una "fórmula mágica" oculta en M1; al contrario, demostró empíricamente qué mecanismos destruyen valor y dónde reside la única viabilidad estructural plausible para una futura especificación **V1.3**:

1. **Hipótesis H1 (Descartar rebotes micro en M1 y `M15_EQUAL_LEVELS`):** Eliminar `A_BOUNCE_SR` y `B_BREAKOUT_RETEST` sobre niveles intradía menores (`M15_SWING`, `M15_EQUAL`, `CB_M15`) reduce drásticamente las pérdidas porque su fricción fija (`0.16–0.33R`) supera al desplazamiento esperado.
2. **Hipótesis H2 (Piso estructural de riesgo relativo al costo):** Exigir que `(spread + comisión) / riesgo_SL <= 0.06R` (esto es, stops estructurales `>= ~18–25 USD` equivalentes o `>= 3.5–5 USD` en `XAUUSD` / `>= 30–45 pts` en `NAS100`, característicos de rupturas/reclaims de `H1`, `H4`, `DAILY` o `NY_AM`) elimina el régimen de pérdida mecánica pura por spread.
3. **Hipótesis H3 (Ruptura / Continuación y Sweep+Reclaim en niveles HTF durante NY_AM):**
   - **Candidato principal a auditar más profundamente:** `D_BREAKOUT_CONTINUATION` sobre niveles `H1_STRUCTURE` / `H4_STRUCTURE` en `XAUUSD` (único segmento amplio que mantuvo esperanza `+0.148R..+0.288R` en `RESEARCH` `N=229` y `+0.209R..+0.259R` en `RESERVED_HOLDOUT` `N=79`).
   - **Candidato secundario en `NAS100`:** `C_SWEEP_RECLAIM` / `D_BREAKOUT_CONTINUATION` filtrado estrictamente a `NY_AM` y `MOMENTUM_ALIGNED` (evitando `ASIA` y `OFF_HOURS`, sin ruido macro USD ±30m), cuyo edge neto cercano a `0R` (`+0.016R` a `+0.034R`) aún es débil y requiere confirmar si una gestión dinámica de salida (p. ej. cierre al final de sesión en lugar de TP fijo) libera cola derecha sin introducir overfitting.
4. **Hipótesis H4 (Regla de neutralidad direccional):** Cualquier regla futura en `XAUUSD` y `NAS100` debe ser **simétrica** o condicionada a un filtro adaptativo verificable, nunca sesgada por el rally 2024–2025.

---

## 7. Artefactos Reproducibles Entregados

- Orquestador y módulos causales: [run_research.py](file:///C:/NanoLabs/NanoLiquidity/research/run_research.py), [phase1_inventory.py](file:///C:/NanoLabs/NanoLiquidity/research/phase1_inventory.py), [phase2_levels.py](file:///C:/NanoLabs/NanoLiquidity/research/phase2_levels.py), [phase3_events_and_momentum.py](file:///C:/NanoLabs/NanoLiquidity/research/phase3_events_and_momentum.py), [phase5_paths.py](file:///C:/NanoLabs/NanoLiquidity/research/phase5_paths.py), [phase6_stats.py](file:///C:/NanoLabs/NanoLiquidity/research/phase6_stats.py), [supplemental_stats.py](file:///C:/NanoLabs/NanoLiquidity/research/supplemental_stats.py), [build_charts.py](file:///C:/NanoLabs/NanoLiquidity/research/build_charts.py).
- Documentación complementaria: [REFERENCIAS_Y_METODOLOGIA.md](file:///C:/NanoLabs/NanoLiquidity/research/REFERENCIAS_Y_METODOLOGIA.md) y [LIMITACIONES_Y_SESGOS.md](file:///C:/NanoLabs/NanoLiquidity/research/LIMITACIONES_Y_SESGOS.md).
- Tablas completas CSV/JSON y 6 gráficos diagnósticos en `research/outputs/` y `research/outputs/charts/`.
