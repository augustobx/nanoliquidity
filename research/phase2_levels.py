"""Fase 2: Descubrimiento causal de niveles S/R (Chung & Bellotti + NanoLiquidity PDH/PDL/Sesiones/M15/EQ/H1/H4)."""

from __future__ import annotations

import json
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import numpy as np
import pandas as pd

from nanoliquidity.liquidity import compute_m15_structural_and_equal_levels, compute_sessions_and_liquidity, detect_pivots
from nanoliquidity.models import Bar, LevelStatus, LiquidityLevel
from nanoliquidity.time_utils import UTC, broker_operational_day


@dataclass
class ResearchLevel:
    level_id: str
    symbol: str
    level_type: str
    category: str
    source_methodology: str  # CHUNG_BELLOTTI_REPLICA | NANOLQ_ORIGINAL | NANOLQ_ADAPTED
    timeframe: str
    direction_side: str  # LOW (Soporte / Pull) | HIGH (Resistencia / Push)
    price: float
    zone_low: float
    zone_high: float
    formed_at_utc: int
    available_from_utc: int
    expires_at_utc: int | None
    origin_session: str = ""
    operational_date: str = ""
    prev_bounces: int = 0
    prev_penetrations: int = 0
    last_reaction_utc: int | None = None
    in_zone_from: str | None = None  # ABOVE | BELOW | None
    in_zone_breached_outer: bool = False
    frozen: bool = False
    status: str = "ACTIVE"  # ACTIVE | PENETRATED | EXPIRED
    confluences_count: int = 0
    confluence_tags: list[str] = field(default_factory=list)


def _df_to_bars(df: pd.DataFrame, symbol: str, tf: str) -> list[Bar]:
    if df.empty:
        return []
    return [
        Bar(
            symbol=symbol,
            timeframe=tf,
            open_time=int(r.open_time),
            close_time=int(r.close_time),
            open=float(r.open),
            high=float(r.high),
            low=float(r.low),
            close=float(r.close),
            tick_volume=int(getattr(r, "tick_volume", 0)),
            spread=int(getattr(r, "spread", 0)),
        )
        for r in df.itertuples(index=False)
    ]


def build_chung_bellotti_levels(
    symbol: str,
    bars: list[Bar],
    timeframe: str,
    lookback_w: int,
    tick_size: float,
    atr_gamma_mult: float = 0.20,
    ttl_hours: int = 72,
    max_active_per_side: int = 12,
) -> list[ResearchLevel]:
    """Réplica causal del algoritmo heurístico de Chung & Bellotti (2021, arXiv:2101.07410).

    Reglas fieles al estudio:
    - Escaneo por ventana móvil de longitud `lookback_w` sobre precios cerrados pasados (`bars[t-W:t]`).
    - Banda/ancho de zona gamma (`zone_low = ref - gamma, zone_high = ref + gamma`) fijada en la creación.
    - Mecanismo de congelamiento (`frozen=True` al detectarse): una vez trazado o penetrado en zona, las cotas de la zona
      NO se recalculan ni desplazan ante fluctuaciones posteriores.
    - Separación limpia entre formación, disponibilidad causal (`available_from_utc`), rebotes previos y penetraciones previas.
    """
    if len(bars) < max(lookback_w + 5, 20):
        return []

    highs = np.array([b.high for b in bars], dtype=np.float64)
    lows = np.array([b.low for b in bars], dtype=np.float64)
    closes = np.array([b.close for b in bars], dtype=np.float64)
    tr = np.maximum(highs[1:] - lows[1:], np.maximum(np.abs(highs[1:] - closes[:-1]), np.abs(lows[1:] - closes[:-1])))
    tr = np.insert(tr, 0, highs[0] - lows[0])
    atr14 = pd.Series(tr).rolling(14, min_periods=5).mean().to_numpy()

    levels: list[ResearchLevel] = []
    active: list[ResearchLevel] = []
    ttl_sec = ttl_hours * 3600

    for i in range(lookback_w, len(bars)):
        b = bars[i]
        now_u = b.close_time
        cur_atr = float(atr14[i]) if np.isfinite(atr14[i]) and atr14[i] > 0 else float(b.high - b.low or tick_size * 10)
        gamma = max(tick_size * 2.0, atr_gamma_mult * cur_atr)

        # Expirar niveles viejos sin reactivarlos
        next_active: list[ResearchLevel] = []
        for lv in active:
            if lv.expires_at_utc is not None and now_u >= lv.expires_at_utc:
                lv.status = "EXPIRED"
                continue
            # Actualizar seguimiento causal de rebote vs penetración en el nivel congelado
            if b.low <= lv.zone_high and b.high >= lv.zone_low:
                lv.frozen = True
                if lv.in_zone_from is None:
                    prev_c = bars[i - 1].close
                    lv.in_zone_from = "ABOVE" if prev_c > lv.zone_high else ("BELOW" if prev_c < lv.zone_low else None)
                    lv.in_zone_breached_outer = False
                if lv.direction_side == "LOW":
                    if b.low < lv.zone_low:
                        lv.in_zone_breached_outer = True
                    if b.close < lv.zone_low:
                        lv.prev_penetrations += 1
                        lv.last_reaction_utc = now_u
                        lv.in_zone_from = None
                        lv.status = "PENETRATED"
                        continue
                else:
                    if b.high > lv.zone_high:
                        lv.in_zone_breached_outer = True
                    if b.close > lv.zone_high:
                        lv.prev_penetrations += 1
                        lv.last_reaction_utc = now_u
                        lv.in_zone_from = None
                        lv.status = "PENETRATED"
                        continue
            elif lv.in_zone_from is not None:
                # Salió de la zona sin cerrar por fuera del borde exterior -> rebote confirmado causalmente
                valid_bounce = (
                    (lv.direction_side == "LOW" and lv.in_zone_from == "ABOVE" and b.close > lv.zone_high and not lv.in_zone_breached_outer)
                    or (lv.direction_side == "HIGH" and lv.in_zone_from == "BELOW" and b.close < lv.zone_low and not lv.in_zone_breached_outer)
                )
                if valid_bounce:
                    lv.prev_bounces += 1
                    lv.last_reaction_utc = now_u
                lv.in_zone_from = None
                lv.in_zone_breached_outer = False

            next_active.append(lv)
        active = next_active

        # Detección de mínimo / máximo de la ventana pasada [i - lookback_w, i) cuando el precio actual ya se alejó >= 0.5*gamma
        win_lo_idx = (i - lookback_w) + int(np.argmin(lows[i - lookback_w : i]))
        win_hi_idx = (i - lookback_w) + int(np.argmax(highs[i - lookback_w : i]))
        min_px = float(lows[win_lo_idx])
        max_px = float(highs[win_hi_idx])

        if win_lo_idx <= i - 2 and b.close > min_px + 0.5 * gamma:
            # Evitar duplicar una zona activa que ya cubre min_px
            if not any(lv.direction_side == "LOW" and lv.zone_low - gamma <= min_px <= lv.zone_high + gamma for lv in active):
                lid = f"CB:{symbol}:{timeframe}:SUP:{bars[win_lo_idx].open_time}"
                new_lv = ResearchLevel(
                    level_id=lid,
                    symbol=symbol,
                    level_type=f"CB_{timeframe}_SUPPORT",
                    category="CHUNG_BELLOTTI",
                    source_methodology="CHUNG_BELLOTTI_REPLICA",
                    timeframe=timeframe,
                    direction_side="LOW",
                    price=round(min_px, 4),
                    zone_low=round(min_px - gamma, 4),
                    zone_high=round(min_px + gamma, 4),
                    formed_at_utc=bars[win_lo_idx].open_time,
                    available_from_utc=now_u,
                    expires_at_utc=now_u + ttl_sec,
                    origin_session=f"CB_{timeframe}",
                    operational_date=broker_operational_day(now_u),
                    frozen=True,
                )
                levels.append(new_lv)
                active.append(new_lv)

        if win_hi_idx <= i - 2 and b.close < max_px - 0.5 * gamma:
            if not any(lv.direction_side == "HIGH" and lv.zone_low - gamma <= max_px <= lv.zone_high + gamma for lv in active):
                lid = f"CB:{symbol}:{timeframe}:RES:{bars[win_hi_idx].open_time}"
                new_lv = ResearchLevel(
                    level_id=lid,
                    symbol=symbol,
                    level_type=f"CB_{timeframe}_RESISTANCE",
                    category="CHUNG_BELLOTTI",
                    source_methodology="CHUNG_BELLOTTI_REPLICA",
                    timeframe=timeframe,
                    direction_side="HIGH",
                    price=round(max_px, 4),
                    zone_low=round(max_px - gamma, 4),
                    zone_high=round(max_px + gamma, 4),
                    formed_at_utc=bars[win_hi_idx].open_time,
                    available_from_utc=now_u,
                    expires_at_utc=now_u + ttl_sec,
                    origin_session=f"CB_{timeframe}",
                    operational_date=broker_operational_day(now_u),
                    frozen=True,
                )
                levels.append(new_lv)
                active.append(new_lv)

        if len(active) > max_active_per_side * 2:
            sup = [x for x in active if x.direction_side == "LOW"][-max_active_per_side:]
            res = [x for x in active if x.direction_side == "HIGH"][-max_active_per_side:]
            active = sup + res

    # Restablecer estado inicial causal (ACTIVE, 0 rebotes/penetraciones) para que scan_events_causal los evalúe sin sesgo de supervivencia futuro
    for lv in levels:
        lv.status = "ACTIVE"
        lv.prev_bounces = 0
        lv.prev_penetrations = 0
        lv.last_reaction_utc = None
        lv.in_zone_from = None
        lv.in_zone_breached_outer = False

    return levels


def build_nanoliquidity_levels(
    symbol: str,
    m5_bars: list[Bar],
    m15_bars: list[Bar],
    h1_bars: list[Bar],
    h4_bars: list[Bar],
    tick_size: float,
    start_utc: int,
    end_utc: int,
    cal_holidays: set[Any] | None = None,
) -> list[ResearchLevel]:
    """Construye los niveles originales de NanoLiquidity (PDH/PDL, Sesiones, M15 Swings, EQH/EQL) más pivots H1 y H4 causales."""
    all_lvls_by_id: dict[str, ResearchLevel] = {}

    # ATR causal M15 para definir un ancho mínimo de banda de prueba en niveles lineales cuando aplique
    m15_highs = np.array([b.high for b in m15_bars], dtype=np.float64) if m15_bars else np.zeros(0)
    m15_lows = np.array([b.low for b in m15_bars], dtype=np.float64) if m15_bars else np.zeros(0)
    m15_times = np.array([b.close_time for b in m15_bars], dtype=np.int64) if m15_bars else np.zeros(0, dtype="int64")
    m15_ranges = pd.Series(m15_highs - m15_lows).rolling(20, min_periods=5).median().to_numpy() if len(m15_bars) else np.zeros(0)

    def _cur_tol(ts_u: int) -> float:
        if len(m15_times) == 0:
            return tick_size * 5.0
        idx = bisect_right(m15_times, ts_u) - 1
        if idx >= 0 and np.isfinite(m15_ranges[idx]) and m15_ranges[idx] > 0:
            return max(tick_size * 2.0, 0.15 * float(m15_ranges[idx]))
        return tick_size * 5.0

    # 1) Pivotes estructurales H1 (TTL 72h) y H4 (TTL 120h) sin lookahead
    for tf, tf_bars, ttl_h in (("H1", h1_bars, 72), ("H4", h4_bars, 120)):
        if len(tf_bars) < 10:
            continue
        pivs = detect_pivots(tf_bars, left=2, right=2, as_of_utc=tf_bars[-1].close_time)
        for p in pivs:
            if p.confirmed_at_utc < start_utc - ttl_h * 3600 or p.confirmed_at_utc > end_utc:
                continue
            lid = f"NL:{symbol}:{tf}_{p.kind}:{p.bar_open_time}"
            tol = _cur_tol(p.confirmed_at_utc)
            all_lvls_by_id[lid] = ResearchLevel(
                level_id=lid,
                symbol=symbol,
                level_type=f"{tf}_SWING_{p.kind}",
                category=f"{tf}_STRUCTURE",
                source_methodology="NANOLQ_ADAPTED",
                timeframe=tf,
                direction_side=p.kind,
                price=round(p.price, 4),
                zone_low=round(p.price - tol, 4),
                zone_high=round(p.price + tol, 4),
                formed_at_utc=p.bar_open_time,
                available_from_utc=p.confirmed_at_utc,
                expires_at_utc=p.confirmed_at_utc + ttl_h * 3600,
                origin_session=tf,
                operational_date=broker_operational_day(p.confirmed_at_utc),
            )

    # 2) Pivotes M15 (2+2, TTL 24h) y Equal Highs/Lows causales en una sola pasada O(N) sobre barras M15 cerradas
    if len(m15_bars) >= 5:
        m15_pivs = detect_pivots(m15_bars, left=2, right=2, as_of_utc=m15_bars[-1].close_time)
        open_to_idx = {b.open_time: i for i, b in enumerate(m15_bars)}
        ttl_24 = 24 * 3600
        active_m15_pivs: list[Any] = []
        for p in m15_pivs:
            if p.confirmed_at_utc > end_utc or p.confirmed_at_utc + ttl_24 < start_utc:
                continue
            # Descartar pivotes ya rotos antes de confirmarse (idéntico a liquidity.py)
            p_idx = open_to_idx.get(p.bar_open_time, -1)
            broken = False
            if p_idx >= 0:
                for b in m15_bars[p_idx + 1 :]:
                    if b.close_time > p.confirmed_at_utc:
                        break
                    if (p.kind == "HIGH" and b.close > p.price + 1e-12) or (p.kind == "LOW" and b.close < p.price - 1e-12):
                        broken = True
                        break
            if broken:
                continue
            active_m15_pivs.append(p)
            tol = _cur_tol(p.confirmed_at_utc)
            lid = f"NL:{symbol}:M15_{'SH' if p.kind == 'HIGH' else 'SL'}:{p.bar_open_time}"
            all_lvls_by_id[lid] = ResearchLevel(
                level_id=lid,
                symbol=symbol,
                level_type="M15_SWING_HIGH" if p.kind == "HIGH" else "M15_SWING_LOW",
                category="M15_STRUCTURE",
                source_methodology="NANOLQ_ADAPTED",
                timeframe="M15",
                direction_side=p.kind,
                price=round(p.price, 4),
                zone_low=round(p.price - tol, 4),
                zone_high=round(p.price + tol, 4),
                formed_at_utc=p.bar_open_time,
                available_from_utc=p.confirmed_at_utc,
                expires_at_utc=p.confirmed_at_utc + ttl_24,
                origin_session=f"M15_{broker_operational_day(p.confirmed_at_utc)}",
                operational_date=broker_operational_day(p.confirmed_at_utc),
            )

        # Clústeres EQH / EQL causales (separación 3..48 barras, tolerancia max(2 ticks, 5% mediana 20 barras))
        m15_full_rng = m15_highs - m15_lows
        used_clusters: set[tuple[int, ...]] = set()
        for kind in ("HIGH", "LOW"):
            kind_pivs = [p for p in active_m15_pivs if p.kind == kind]
            for i in range(len(kind_pivs)):
                pi = kind_pivs[i]
                idx_i = open_to_idx.get(pi.bar_open_time)
                if idx_i is None:
                    continue
                cluster = [pi]
                for j in range(i + 1, len(kind_pivs)):
                    pj = kind_pivs[j]
                    idx_j = open_to_idx.get(pj.bar_open_time)
                    if idx_j is None:
                        continue
                    sep = idx_j - idx_i
                    if sep < 3:
                        continue
                    if sep > 48:
                        break
                    w_start = max(0, idx_j - 19)
                    med_rng = float(np.median(m15_full_rng[w_start : idx_j + 1])) if idx_j >= w_start else 0.0
                    eq_tol = max(2.0 * tick_size, 0.05 * med_rng)
                    c_prices = [x.price for x in cluster] + [pj.price]
                    if (max(c_prices) - min(c_prices)) <= eq_tol + 1e-12:
                        cluster.append(pj)
                if len(cluster) >= 2:
                    sig = tuple(p.bar_open_time for p in cluster)
                    if sig in used_clusters:
                        continue
                    used_clusters.add(sig)
                    conf_ts = max(p.confirmed_at_utc for p in cluster)
                    zlo = round(min(p.price for p in cluster), 4)
                    zhi = round(max(p.price for p in cluster), 4)
                    ref_px = zhi if kind == "HIGH" else zlo
                    lid = f"NL:{symbol}:{'EQH' if kind == 'HIGH' else 'EQL'}:{cluster[0].bar_open_time}_{cluster[-1].bar_open_time}"
                    all_lvls_by_id[lid] = ResearchLevel(
                        level_id=lid,
                        symbol=symbol,
                        level_type="M15_EQUAL_HIGHS" if kind == "HIGH" else "M15_EQUAL_LOWS",
                        category="M15_EQUAL_LEVELS",
                        source_methodology="NANOLQ_ADAPTED",
                        timeframe="M15",
                        direction_side=kind,
                        price=round(ref_px, 4),
                        zone_low=zlo,
                        zone_high=zhi,
                        formed_at_utc=cluster[0].bar_open_time,
                        available_from_utc=conf_ts,
                        expires_at_utc=conf_ts + ttl_24,
                        origin_session=f"M15_EQ_{broker_operational_day(conf_ts)}",
                        operational_date=broker_operational_day(conf_ts),
                    )

    # 3) Sesiones (ASIA/LONDRES/NY) y PDH/PDL evaluados en cierres de cada bloque de 4h H4 (rápido y causal)
    m5_closed_t = np.array([b.close_time for b in m5_bars], dtype=np.int64)
    eval_times = sorted({int(b.close_time) for b in h4_bars if start_utc - 48 * 3600 <= b.close_time <= end_utc})
    existing_map: dict[str, LiquidityLevel] = {}

    for ts in eval_times:
        i5 = bisect_right(m5_closed_t, ts)
        if i5 < 20:
            continue
        w5 = m5_bars[max(0, i5 - 650) : i5]
        _, comp_lvls = compute_sessions_and_liquidity(
            symbol,
            w5,
            ts,
            tick_size,
            consolidate_ticks=1,
            existing_levels=existing_map,
            m15_bars=None,
            calendar_holidays=cal_holidays,
        )
        for lv in comp_lvls:
            existing_map[lv.level_id] = lv
            if lv.level_id not in all_lvls_by_id:
                tol = _cur_tol(lv.available_from_utc)
                tf_lbl = "D1" if lv.category == "DAILY" else "SESSION"
                all_lvls_by_id[lv.level_id] = ResearchLevel(
                    level_id=lv.level_id,
                    symbol=symbol,
                    level_type=lv.level_type,
                    category=lv.category,
                    source_methodology="NANOLQ_ORIGINAL",
                    timeframe=tf_lbl,
                    direction_side=lv.direction_side,
                    price=round(lv.price, 4),
                    zone_low=round(lv.price - tol, 4),
                    zone_high=round(lv.price + tol, 4),
                    formed_at_utc=lv.formed_at_utc,
                    available_from_utc=lv.available_from_utc,
                    expires_at_utc=lv.expires_at_utc,
                    origin_session=lv.origin_session,
                    operational_date=lv.operational_date,
                )

    return sorted(all_lvls_by_id.values(), key=lambda x: x.available_from_utc)


def annotate_causal_confluences(levels: list[ResearchLevel], tol_mult: float = 0.0005) -> None:
    """Etiqueta causalmente confluencias activas en la creación de cada nivel (sin mirar niveles futuros)."""
    # Ordenar por available_from_utc para garantizar que solo se cuenten niveles ya disponibles <= available_from_utc
    ordered = sorted(levels, key=lambda x: x.available_from_utc)
    active_pool: list[ResearchLevel] = []
    for lv in ordered:
        t_u = lv.available_from_utc
        active_pool = [p for p in active_pool if (p.expires_at_utc is None or p.expires_at_utc > t_u) and p.available_from_utc <= t_u]
        tol = max(abs(lv.zone_high - lv.zone_low), lv.price * tol_mult)
        tags: list[str] = []
        for other in active_pool:
            if other.level_id == lv.level_id or other.direction_side != lv.direction_side:
                continue
            if abs(other.price - lv.price) <= tol:
                tags.append(other.level_type)
        lv.confluences_count = len(set(tags))
        lv.confluence_tags = sorted(set(tags))[:5]
        active_pool.append(lv)
