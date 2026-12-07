# Auditoría y Validación Focalizada de los Dos Candidatos Positivos (`XAUUSD` 4R)

**Fecha de cierre:** 7 de diciembre de 2026  
**Alcance:** Validación estrictamente causal, fiel a ejecución y sin contaminación externa sobre únicamente los dos candidatos positivos de la investigación previa:
- **Candidato A:** `XAUUSD` · `D_BREAKOUT_CONTINUATION` · `H1_STRUCTURE` · Objetivo congelado `4R` neto
- **Candidato B:** `XAUUSD` · `B_BREAKOUT_RETEST` · `DAILY` (`PDH/PDL`) · Objetivo congelado `4R` neto

**Restricciones respetadas:** No se modificó el motor productivo V1.2 (`nanoliquidity/*`, `config.json`, `static/*`), no se creó V1.3, no se realizaron búsquedas de nuevas estrategias ni barridos paramétricos, no se descargaron históricos nuevos y no se modificó `NanoMachineGun`. La configuración permanece en `MONITOR_ONLY`.

> [!WARNING]
> **Etiqueta obligatoria de exposición:** TODOS los períodos evaluados (`Feb 2024–Dic 2025`, `Ene–Jul 2026` y `Ago–Dic 2026`) se consideran **períodos históricos EXPUESTOS** por haber sido consultados en fases anteriores de la investigación cuantitativa. Ningún resultado aquí presentado constituye una validación fuera de muestra virgen.

---

## 1. Veredicto Ejecutivo

**Ninguno de los dos candidatos sobrevive una validación causal, fiel a ejecución y libre de contaminación externa.**

Las esperanzas positivas aparentes reportadas en la investigación previa (**Candidato A:** `+0.2883R` en investigación y `+0.2589R` en holdout; **Candidato B:** `+0.7766R` en investigación y `+0.2836R` en holdout) eran **artefactos metodológicos**. Al corregir los defectos de disponibilidad causal, expiración, de-clustering contaminado, valoración temporal `TIME_CLOSE`, orden de ejecución post-señal y alineación de riesgo `4R` neto con `nanoliquidity/risk.py`:

| Candidato | Período EXPUESTO (Modo) | Antes: N sel. (Previo) | Antes: Exp. previa | Después Consolidado (Orig) | Después: N sel. | Después: WR 4R | Después: Exp. Neta `R_net` [IC 95% diario] | Profit Factor |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Candidato A** (`H1 Breakout`) | `RESEARCH_2024_2025` (`OHLC_M1`) | 229 | `+0.2883R` | **-0.0512R** (`-63.78R`) | 1,246 | 17.42% | `-0.0512R` `[-0.1703, +0.0661]` | 0.9352 |
| **Candidato A** (`H1 Breakout`) | `HOLDOUT_ENE_JUL_2026` (`OHLC_M1`) | 79 | `+0.2589R` | **+0.0187R** (`+6.66R`) | 356 | 18.54% | `+0.0187R` `[-0.1870, +0.2226]` | 1.0242 |
| **Candidato A** (`H1 Breakout`) | `TICK_DIAG_AGO_DIC_2026` (`OHLC_M1`) | 35 | `-0.2957R` | **-0.3500R** (`-70.36R`) | 201 | 11.44% | `-0.3500R` `[-0.5290, -0.1320]` | 0.5872 |
| **Candidato A** (`H1 Breakout`) | `TICK_DIAG_AGO_DIC_2026` (**`TICKS_REAL`**) | 35 | `-0.2957R` | **-0.3514R** (`-70.63R`) | 201 | 11.44% | `-0.3514R` `[-0.5297, -0.1332]` | 0.5856 |
| **Candidato B** (`Daily PDH/PDL`) | `RESEARCH_2024_2025` (`OHLC_M1`) | 41 | `+0.7766R` | **-0.0108R** (`-1.86R`) | 172 | 19.77% | `-0.0108R` `[-0.2958, +0.2907]` | 0.9865 |
| **Candidato B** (`Daily PDH/PDL`) | `HOLDOUT_ENE_JUL_2026` (`OHLC_M1`) | 19 | `+0.2836R` | **+0.0787R** (`+4.01R`) | 51 | 21.57% | `+0.0787R` `[-0.5050, +0.6350]` | 1.1004 |
| **Candidato B** (`Daily PDH/PDL`) | `TICK_DIAG_AGO_DIC_2026` (`OHLC_M1`) | 4 | `+1.4864R` | **-0.8148R** (`-22.00R`) | 27 | 3.70% | `-0.8148R` `[-1.0000, -0.2972]` | 0.1539 |
| **Candidato B** (`Daily PDH/PDL`) | `TICK_DIAG_AGO_DIC_2026` (**`TICKS_REAL`**) | 4 | `+1.4864R` | **-0.8148R** (`-22.00R`) | 27 | 3.70% | `-0.8148R` `[-1.0000, -0.2972]` | 0.1539 |

En el acumulado 2024–2026 (`35` meses de calendario, con `TICKS_REAL` en Ago–Dic 2026), el **Candidato A consolidado** suma **`-127.748R`** sobre `1,803` operaciones (`15` meses positivos vs `20` negativos), y el **Candidato B consolidado** suma **`-19.847R`** sobre `250` operaciones (`16` meses positivos vs `19` negativos).

![Comparativa Antes vs Después](outputs/charts/00_before_vs_after_corrections.png)

---

## 2. Diagnóstico Técnico de los Defectos Detectados y Corregidos

### 2.1 Disponibilidad causal intrabarra y niveles `PDH/PDL` evaluados en H4
1. **Lookahead intrabarra en M5 (`phase3_events_and_momentum.py`):** El puntero `lvl_ptr` añadía niveles con `available_from_utc <= b5.close_time` **antes** de evaluar el cruce de la propia barra `b5` (`[b5.open_time, b5.close_time]`). Un nivel confirmado dentro de la ventana de 5 minutos podía ser usado como si ya existiese antes del rompimiento.
   - **Corrección (`scanner.py`):** Exigencia explícita `lv.available_from_utc <= b5.open_time` para toda señal OHLC M5 y M1.
2. **Retroactividad de `PDH/PDL` mediante evaluaciones H4 (`phase2_levels.py` + `liquidity.py`):** En `compute_sessions_and_liquidity`, cada `PDH/PDL` recibía `formed_at_utc = available_from_utc = día_anterior.close_time`, aunque el cálculo real ocurría en el cierre de evaluación H4 posterior `ts`. De los `1,420` niveles `PDH/PDL` generados entre 2024 y 2026, **`292` presentaron retraso entre el cierre nominal del día y la evaluación H4** (`mediana >0 = 300s`, **`máximo = 195,300s`** tras fines de semana/feriados).
   - **Corrección (`causal_levels.py`):** `available_from_utc = max(lv.available_from_utc, eval_h4_ts)`. Todo el inventario y auditoría de retrasos queda exportado en [pdh_pdl_retro_availability_audit.csv](outputs/pdh_pdl_retro_availability_audit.csv).

### 2.2 Persistencia infinita ("niveles zombie") y expiración diferida
1. **`PDH/PDL` sin expiración (`expires_at_utc = None`):** En la investigación previa, un `PDH/PDL` no expiraba nunca. El **`40.5%` (`96/237`)** de las señales previas de Candidato B en investigación dispararon sobre niveles diarios de **1 a 30 días de antigüedad** (máximo observada: **`724.45 horas`** = más de un mes).
   - **Corrección (`causal_levels.py`):** Cada `PDH`/`PDL` expira en el instante causal `available_from_utc` en que se calcula el `PDH`/`PDL` de la jornada operativa completa siguiente (con tope máximo absoluto de `96h`). Esto redujo las señales válidas de Candidato B de `237 -> 172` en 2024–2025, `80 -> 51` en Ene–Jul 2026 y `40 -> 27` en Ago–Dic 2026.
2. **Expiración diferida (`idx1 % 60`):** La limpieza horaria permitía usar niveles `H1_STRUCTURE` caducados hasta 59 minutos después de su TTL de 72h (detectados `5` eventos pasados de 72h en la corrida previa, hasta `86.33h`). Además, los watchers de retesteo de 15m (`900s`) no comprobaban expiración del nivel subyacente ni caducidad estricta en cada barra M1.
   - **Corrección (`scanner.py`):** Validación en **cada barra M1 y M5** (`b5.open_time < lv.expires_at_utc` y `b5.close_time < lv.expires_at_utc` para breakouts; `t_u <= deadline` y `t_u < lv.expires_at_utc` para watchers). Se registraron **`105` rechazos causales** específicos auditados en [defect_rejected_events.csv](outputs/defect_rejected_events.csv): **`96` `SETUP_DEADLINE_EXPIRED`** en Candidato B y **`9` `EXPIRED_BEFORE_M5_CLOSE`** en Candidato A.

### 2.3 Dirección de la vela de ruptura (`abs(close - open)`)
- `phase3_events_and_momentum.py` calculaba `abs(b5.close - b5.open) / range >= 0.35`, permitiendo que una vela **bajista** emitiera una señal **`BUY`** tras un gap de apertura por encima de la resistencia (o viceversa).
- Se encontraron **`7` eventos contradictorios en Candidato A** (`5` en 2024–2025 todos perdedores `-1.0R`; `2` en Ene–Jul 2026: `1 TP`, `1 SL`; `0` en Ago–Dic 2026) y **`0` en Candidato B** (en su ruptura M5 previa al retest).
- **Decisión metodológica:** Siguiendo la consigna de no elegir automáticamente una variante más favorable, preservamos explícitamente ambas: `ORIGINAL_ABS_BODY` y `COHERENT_CANDLE`, además de aislar `CONTRADICTORY_ONLY`.

### 2.4 Horizontes, valoración `TIME_CLOSE` y motor de ejecución / riesgo `4R`
1. **Penalización silenciosa de `OPEN_END`:** `phase6_stats.py` imputaba todo evento que llegaba vivo a las 24h (`OPEN_END`) como si hubiese tocado SL (`-1R - comm_r`), distorsionando tanto `48` operaciones consolidadas de Candidato A en 2024–2025 como `17` en Ene–Jul 2026 y `8` en Ago–Dic 2026 (`0` en Candidato B porque su duración mediana es 2–8 min).
   - **Corrección:** Separamos explícitamente: (a) recorridos descriptivos hasta `120m` (`mfe_120m_r_net`, `mae_120m_r_net`), (b) carrera SL vs TP hasta `24h` (`86,400s`), y (c) salida temporal real marcada al cierre ejecutable Bid/Ask (`TIME_CLOSE`), conservando `r_net_open_as_sl` solo como columna de referencia legada (`-0.1289R` vs `-0.0512R` en Cand A 2024–2025).
2. **Precio de fill post-señal y rechazo pre-fill:** En lugar de rellenar al cierre exacto de la vela señal, ejecutamos al primer precio disponible **posterior** a la señal (apertura M1 siguiente + spread en OHLC; primer tick `t_msc >= signal_ms` Bid/Ask real en Ago–Dic 2026). Esto rechazó **`2` eventos `CAND_A` en Ene–Jul 2026** por `REJECTED_PRE_FILL_SL_BREACH` (gaps de apertura que ya nacieron por debajo/encima del SL).
3. **Alineación exacta del TP 4R neto con `nanoliquidity/risk.py`:** El denominador real de pérdida en el motor productivo incluye la comisión round-trip (`$7.34/lote` en `XAUUSD`): `net_sl_usd = gross_sl_usd + commission_usd`. En la tabla maestra reportamos la esperanza bajo ambos denominadores (`exp_r_net` y `exp_r_gross_denom`). En **Candidato B**, cuyo SL promedio es muy ajustado (`1.64` pts en 2024–2025), la comisión consume **`$1.50` de promedio sobre `$22.64` de riesgo bruto** (`6.6%` del riesgo antes del spread).

### 2.5 Contaminación externa en la consolidación (`phase6_stats.py`) — La causa principal del falso positivo
- La investigación previa aplicaba el de-clustering de 30 minutos agrupando globalmente por `(symbol, scenario, direction)` sin separar `level_category` (`H1_STRUCTURE`, `DAILY`, `M15_STRUCTURE`, `CB_NOISE`, `SESSION`).
- En consecuencia:
  - En Candidato A (`RESEARCH`), **`1,763` de `1,992` señales (`88.5%`)** fueron descartadas porque una señal previa en `M15` o `CB` ocurrió dentro de los 30 minutos anteriores. Las **`229`** operaciones resultantes de `+0.2883R` eran un subconjunto accidentalmente filtrado por otros niveles ajenos al candidato. Al aislar Candidato A por sí solo y consolidar únicamente por solapamiento real de posición activa (`max 1 posición`), emergen **`1,246`** operaciones con esperanza **`-0.0512R`**.
  - En Candidato B (`RESEARCH`), **`196` de `237` señales (`82.7%`)** quedaron ocultas por niveles ajenos + niveles zombie, dejando solo **`41`** operaciones (`+0.7766R`) frente a las **`172`** causales reales (`-0.0108R`).
- Adicionalmente, se abandona cualquier afirmación de "independencia estadística" por espaciado de 30m: usamos **intervalos de confianza clusterizados por día calendario (bootstrap diario)** que preservan la correlación intradiaria, y medimos explícitamente la duración real (hasta `385–471 min` en p90 para Cand A) y los solapamientos internos y cruzados `A ↔ B`.

---

## 3. Resultados Completos por Candidato y Variante

### 3.1 Candidato A — `XAUUSD` `D_BREAKOUT_CONTINUATION` (`H1_STRUCTURE`, `4R` neto)

| Período (`Modo`) | Variante & Scope | N Bruto (Rech. Pre-fill) | N Sel. (Contrad.) | Freq/día | TP / SL / TIME_CLOSE | WR 4R [IC Wilson 95%] | `Exp R_net` [IC 95% diario] | `Exp R_gross` | `Sum R_net` | PF |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `RESEARCH_2024_2025` (`OHLC_M1`, 586d) | `ORIG_ABS_BODY` · `CONS` | 1,992 (0) | 1,246 (3) | 2.13 | 217 / 981 / 48 | 17.42% `[15.41, 19.62]` | **-0.0512R** `[-0.1703, +0.0661]` | -0.0549R | -63.777R | 0.9352 |
| `RESEARCH_2024_2025` (`OHLC_M1`, 586d) | `COHERENT_CANDLE` · `CONS` | 1,987 (0) | 1,243 (0) | 2.12 | 217 / 978 / 48 | 17.46% `[15.45, 19.67]` | **-0.0489R** `[-0.1512, +0.0549]` | -0.0525R | -60.777R | 0.9381 |
| `RESEARCH_2024_2025` (`OHLC_M1`, 586d) | `ORIG_ABS_BODY` · `RAW_EXEC` | 1,992 (0) | 1,992 (5) | 3.40 | 377 / 1,530 / 85 | 18.93% `[17.27, 20.71]` | +0.0328R `[-0.0936, +0.1547]` | +0.0315R | +65.308R | 1.0424 |
| `HOLDOUT_ENE_JUL_2026` (`OHLC_M1`, 181d) | `ORIG_ABS_BODY` · `CONS` | 632 (2) | 356 (2) | 1.97 | 66 / 273 / 17 | 18.54% `[14.85, 22.90]` | **+0.0187R** `[-0.1870, +0.2226]` | +0.0189R | +6.662R | 1.0242 |
| `HOLDOUT_ENE_JUL_2026` (`OHLC_M1`, 181d) | `COHERENT_CANDLE` · `CONS` | 630 (2) | 354 (0) | 1.96 | 66 / 271 / 17 | 18.64% `[14.93, 23.03]` | **+0.0245R** `[-0.1816, +0.2400]` | +0.0246R | +8.660R | 1.0317 |
| `HOLDOUT_ENE_JUL_2026` (`OHLC_M1`, 181d) | `ORIG_ABS_BODY` · `RAW_EXEC` | 632 (2) | 630 (2) | 3.48 | 118 / 466 / 46 | 18.73% `[15.88, 21.96]` | +0.0828R `[-0.1035, +0.2920]` | +0.0838R | +52.146R | 1.1108 |
| `TICK_DIAG_AGO_DIC_2026` (`OHLC_M1`, 85d) | `ORIG_ABS_BODY` · `CONS` | 293 (0) | 201 (0) | 2.36 | 23 / 170 / 8 | 11.44% `[7.75, 16.58]` | **-0.3500R** `[-0.5290, -0.1320]` | -0.3552R | -70.359R | 0.5872 |
| `TICK_DIAG_AGO_DIC_2026` (**`TICKS_REAL`**, 85d) | `ORIG_ABS_BODY` · `CONS` | 293 (0) | 201 (0) | 2.36 | 23 / 170 / 8 | 11.44% `[7.75, 16.58]` | **-0.3514R** `[-0.5297, -0.1332]` | -0.3565R | -70.633R | 0.5856 |
| `TICK_DIAG_AGO_DIC_2026` (**`TICKS_REAL`**, 85d) | `ORIG_ABS_BODY` · `RAW_EXEC` | 293 (0) | 293 (0) | 3.45 | 40 / 240 / 13 | 13.65% `[10.19, 18.06]` | -0.2296R `[-0.4602, +0.0306]` | -0.2332R | -67.276R | 0.7213 |

- **Desglose anual consolidado OHLC (Cand A `ORIG_ABS_BODY`):**
  - `2024`: `n=597`, WR `15.41%`, `Exp = -0.1277R`, `Sum = -76.252R`.
  - `2025`: `n=649`, WR `19.26%`, `Exp = +0.0192R`, `Sum = +12.474R`.
  - `2026`: `n=557`, WR `15.98%`, `Exp = -0.1144R`, `Sum = -63.698R`.
- **Diferencia entre `RAW_EXECUTED` y `CONSOLIDATED`:** Al ignorar límites de exposición concurrente (`717` excluidas por exposición activa abierta + `395` duplicados en la misma barra), `RAW_EXECUTED` parece brevemente positiva en 2024–2025 (`+0.0328R`), pero apila múltiples apuestas idénticas en la misma dirección durante tendencias puntuales y colapsa igual en ticks reales 2026 (`-0.2296R`). No es operable sin apalancamiento descontrolado.

### 3.2 Candidato B — `XAUUSD` `B_BREAKOUT_RETEST` (`DAILY PDH/PDL`, `4R` neto)

En Candidato B hubo **`0` velas M5 de ruptura contradictorias**, `0` rechazos pre-fill y `0` solapamientos internos (`CONSOLIDATED == RAW_EXECUTED` y `ORIGINAL_ALL_M5 == COHERENT_M5_AND_M1`), además de **`0` eventos `TIME_CLOSE`** (todas resolvieron dentro de las 24h):

| Período (`Modo`) | N Bruto / Sel. | Freq/día | TP / SL | WR 4R [IC Wilson 95%] | `Exp R_net` [IC 95% diario] | `Exp R_gross` | `Sum R_net` | PF | SL medio / mediano |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `RESEARCH_2024_2025` (`OHLC_M1`, 586d) | 172 | 0.29 | 34 / 138 | 19.77% `[14.50, 26.35]` | **-0.0108R** `[-0.2958, +0.2907]` | -0.0137R | -1.863R | 0.9865 | `1.64` / `1.42` pts |
| `HOLDOUT_ENE_JUL_2026` (`OHLC_M1`, 181d) | 51 | 0.28 | 11 / 40 | 21.57% `[12.49, 34.63]` | **+0.0787R** `[-0.5050, +0.6350]` | +0.0833R | +4.014R | 1.1004 | `4.83` / `3.32` pts |
| `TICK_DIAG_AGO_DIC_2026` (`OHLC_M1`, 85d) | 27 | 0.32 | 1 / 26 | 3.70% `[0.66, 18.28]` | **-0.8148R** `[-1.0000, -0.2972]` | -0.8335R | -21.998R | 0.1539 | `3.71` / `2.98` pts |
| `TICK_DIAG_AGO_DIC_2026` (**`TICKS_REAL`**, 85d) | 27 | 0.32 | 1 / 26 | 3.70% `[0.66, 18.28]` | **-0.8148R** `[-1.0000, -0.2972]` | -0.8335R | -21.998R | 0.1539 | `3.72` / `2.99` pts |

- **Desglose anual consolidado:** `2024`: `n=78`, `-0.1015R` (`-7.917R`); `2025`: `n=94`, `+0.0644R` (`+6.054R`); `2026`: `n=78`, `-0.2306R` (`-17.984R`).

---

## 4. Inestabilidad Direccional, Mensual, Costos y Calidad de Datos

### 4.1 Inestabilidad Direccional (`BUY` vs `SELL` — Vista Consolidada)
Ninguno de los dos candidatos exhibe estabilidad entre `BUY` y `SELL` a lo largo del tiempo (en 2024–2025 predomina `BUY` y en 2026 se invierte o colapsan ambos):

| Candidato | Período (`Modo`) | `BUY`: N (WR%) / `Exp R_net` / PF | `SELL`: N (WR%) / `Exp R_net` / PF |
| :--- | :--- | :--- | :--- |
| `CAND_A` | `RESEARCH_2024_2025` (`OHLC_M1`) | `720` (19.86%) · **`+0.0717R`** · PF `1.0936` | `526` (14.07%) · **`-0.2194R`** · PF `0.7332` |
| `CAND_A` | `HOLDOUT_ENE_JUL_2026` (`OHLC_M1`) | `168` (17.26%) · `+0.0363R` · PF `1.0483` | `188` (19.68%) · `+0.0030R` · PF `1.0038` |
| `CAND_A` | `TICK_DIAG_AGO_DIC_2026` (`TICKS_REAL`) | `91` (8.79%) · **`-0.4834R`** · PF `0.4501` | `110` (13.64%) · **`-0.2422R`** · PF `0.7055` |
| `CAND_B` | `RESEARCH_2024_2025` (`OHLC_M1`) | `106` (22.64%) · **`+0.1331R`** · PF `1.1720` | `66` (15.15%) · **`-0.2419R`** · PF `0.7149` |
| `CAND_B` | `HOLDOUT_ENE_JUL_2026` (`OHLC_M1`) | `26` (15.38%) · **`-0.2305R`** · PF `0.7276` | `25` (28.00%) · **`+0.4003R`** · PF `1.5560` |
| `CAND_B` | `TICK_DIAG_AGO_DIC_2026` (`TICKS_REAL`) | `8` (0.00%) · **`-1.0000R`** · PF `0.0000` | `19` (5.26%) · **`-0.7368R`** · PF `0.2223` |

### 4.2 Consistencia Mensual, Recorridos 120m y Solapamientos
- **Estabilidad mensual (`35` meses de `2024-02` a `2026-12`):**
  - `CAND_A` (`ORIGINAL_ABS_BODY` consolidado): **`15` meses positivos vs `20` negativos** (`mejor: 2026-06 +0.3694R [n=50]`, `peor: 2026-08 -1.0000R [n=4]`).
  - `CAND_B` (`ORIGINAL_ALL_M5` consolidado): **`16` meses positivos vs `19` negativos** (`mejor: 2026-07 +1.5008R [n=10]`, `peor: 2024-02 -1.0000R [n=5]`).
- **Recorridos hasta 120m (`mfe_120m_r_net` / `mae_120m_r_net` medianos):**
  - `CAND_A`: `MFE_120m = 1.432R`, `MAE_120m = 1.477R`, `ret_120m medio = -0.0595R`.
  - `CAND_B`: `MFE_120m = 3.712R`, `MAE_120m = 4.029R`, `ret_120m medio = -0.2023R` (SL tan estrecho que supera 4R de excursión en ambas direcciones en minutos: duración mediana `4–7.5 min` en `RESEARCH`/`HOLDOUT` y `2.08 min` en `TICKS_REAL`).
- **Solapamientos entre Candidato A y Candidato B ([candidates_overlaps_summary.csv](outputs/candidates_overlaps_summary.csv)):**
  - Pares consolidados superpuestos en tiempo real `[entry_utc, exit_utc]`: **`146` pares (`2,439.0 min`)** en `RESEARCH`, **`39` pares (`369.0 min`)** en `HOLDOUT`, y **`24` pares (`396.5 min` en Ticks / `410.0 min` en OHLC)** en `TICK_DIAG`. En los días con señal de Candidato B, prácticamente toda su operativa coincide simultáneamente con una posición abierta de Candidato A (`85%` en Research, `76%` en Holdout, `93%` en Ticks).

### 4.3 Sensibilidad a Spread (`1.5x` / `2.0x`), Comisiones y Fidelidad Ticks vs OHLC
- **Sensibilidad de Spread (sin rechazos por `0.15` salvo incremento marginal en distancias estrechas):**
  - `CAND_A` (`RESEARCH`): `-0.0512R -> -0.0721R (1.5x) -> -0.0942R (2.0x)`.
  - `CAND_B` (`RESEARCH`): `-0.0108R -> -0.0983R (1.5x) -> -0.0984R (2.0x)` (alta fragilidad al spread: con `1.64` pts de SL medio, `mean_spread_frac_sl` alcanza **`10.90%`**, y la comisión media es **`$1.50`** vs `$22.64` de SL bruto).
- **Fidelidad Ticks Reales vs OHLC M1 (`Ago–Dic 2026`, `85` días):**
  - `CAND_A` (`CONSOLIDATED`): `OHLC_M1 = -0.3500R` (`PF 0.5872`) vs `TICKS_REAL = -0.3514R` (`PF 0.5856`), `ambig_sl_first_count = 0` en todos los slices (el comportamiento intrabarra no generó divergencia estructural porque el fallo viene de la propia señal).
  - `CAND_B` (`CONSOLIDATED`): `OHLC_M1 = -0.8148R` vs `TICKS_REAL = -0.8148R` (exactamente los mismos `1 TP` y `26 SL`).
- **Cobertura de datos incompletos (`data_incomplete`):** `671` ejecutadas en `CAND_A` (de las cuales **`611` entraron en viernes** tocando el cierre del fin de semana dentro del horizonte de 24h) y `59` en `CAND_B` (`51` en viernes); `0` retrasos de entrada `>300s` entre las ejecutadas (los `2` gaps de apertura de fin de semana que rompían SL fueron interceptados antes por `REJECTED_PRE_FILL_SL_BREACH`).

---

## 5. Auditoría Visual (Gráficos M1/M5/H1) y Artefactos Exportados

Se generaron sistemáticamente gráficos de velas multi-temporalidad (`H1 Estructura`, `M5 Ruptura`, `M1 Ejecución`) sin selección tendenciosa:

| Archivo | Qué evidencia |
| :--- | :--- |
| [00_before_vs_after_corrections.png](outputs/charts/00_before_vs_after_corrections.png) | Colapso de esperanza al eliminar lookahead, zombie levels y de-clustering contaminado |
| [cand_A_01_winner_tp.png](outputs/charts/cand_A_01_winner_tp.png) | Operación ganadora típica `4R` en `CAND_A` |
| [cand_A_02_loser_sl.png](outputs/charts/cand_A_02_loser_sl.png) | Operación perdedora típica en SL en `CAND_A` |
| [cand_A_03_time_close.png](outputs/charts/cand_A_03_time_close.png) | Cierre temporal real a 24h (`TIME_CLOSE` en `-0.3367R` vs `-1.0R` legado) |
| [cand_A_04_rejected_prefill.png](outputs/charts/cand_A_04_rejected_prefill.png) | Rechazo causal `REJECTED_PRE_FILL_SL_BREACH` tras gap de fin de semana |
| [cand_a_05_defect_rejected_causal.png](outputs/charts/cand_a_05_defect_rejected_causal.png) | Rechazo causal de nivel `H1_SWING_LOW` expirado antes de cierre M5 |
| [cand_A_06_contradictory_candle.png](outputs/charts/cand_A_06_contradictory_candle.png) | Anomalía `Coh=False`: vela alcista disparando `SELL` por `abs(close - open)` |
| [cand_B_01_winner_tp.png](outputs/charts/cand_B_01_winner_tp.png) | Operación ganadora `4R` en `CAND_B` (`PDH/PDL` causal vigente) |
| [cand_B_02_loser_sl.png](outputs/charts/cand_B_02_loser_sl.png) | Stop-out típico de alta velocidad en `CAND_B` |
| [cand_b_05_defect_rejected_causal.png](outputs/charts/cand_b_05_defect_rejected_causal.png) | Rechazo `SETUP_DEADLINE_EXPIRED` en watcher M1 de `CAND_B` |

### Inventario de Archivos Exportados (`research/candidates_audit/`)
- Código auditado: [causal_levels.py](causal_levels.py), [scanner.py](scanner.py), [execution_and_paths.py](execution_and_paths.py), [consolidation.py](consolidation.py), [charts.py](charts.py), [run_audit.py](run_audit.py)
- Pruebas unitarias de causalidad: [test_candidates_audit.py](../../tests/test_candidates_audit.py) (`5/5` aprobadas)
- Tablas individuales exhaustivas:
  - [candidate_A_events.csv](outputs/candidate_A_events.csv) (`2,917` eventos individuales `OHLC_M1` con motivo de exclusión y coherencia)
  - [candidate_B_events.csv](outputs/candidate_B_events.csv) (`250` eventos individuales `OHLC_M1`)
  - [candidate_A_ticks_aug_dec_2026.csv](outputs/candidate_A_ticks_aug_dec_2026.csv) y [candidate_B_ticks_aug_dec_2026.csv](outputs/candidate_B_ticks_aug_dec_2026.csv) (`TICKS_REAL` Bid/Ask reales)
  - [candidate_levels_inventory.csv](outputs/candidate_levels_inventory.csv) (`5,872` niveles `H1_STRUCTURE` + `PDH/PDL` causales)
  - [pdh_pdl_retro_availability_audit.csv](outputs/pdh_pdl_retro_availability_audit.csv) (`1,420` niveles diarios auditados contra evaluación H4)
  - [defect_rejected_events.csv](outputs/defect_rejected_events.csv) (`105` señales antiguas bloqueadas por causalidad/expiración)
- Resúmenes agregados: [candidates_summary_master.csv](outputs/candidates_summary_master.csv), [candidates_before_vs_after.csv](outputs/candidates_before_vs_after.csv), [candidates_by_direction.csv](outputs/candidates_by_direction.csv), [candidates_monthly.csv](outputs/candidates_monthly.csv), [candidates_overlaps_summary.csv](outputs/candidates_overlaps_summary.csv), [audit_metadata.json](outputs/audit_metadata.json).

---

## 6. Conclusión Operativa

Ni `XAUUSD D_BREAKOUT_CONTINUATION (H1_STRUCTURE, 4R)` ni `XAUUSD B_BREAKOUT_RETEST (DAILY PDH/PDL, 4R)` poseen ventaja estadística explotable tras corregir los sesgos de investigación. No deben promoverse a V1.2 ni habilitarse en `DEMO` o `LIVE` en su forma actual.
